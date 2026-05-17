# Log Agent — Parser Layer Design

**Status:** Draft v0.1
**Scope:** Parser layer only. RCA, chat, knowledge base, and LLM integration are out of scope for this document.
**Goal:** Lock the contract between the parser layer and everything downstream so that downstream components can be built without coupling to log format details.

---

## 1. Design Principles

1. **Tool-specific where it pays, generic where it must.** Specific parsers for known EDA tools (starting with Innovus), with a generic Drain3-based fallback for everything else.
2. **One contract.** Every parser produces the same `Event` schema. Downstream code never knows which parser produced an event.
3. **Streaming, never load whole file.** Large logs (multi-GB) must be processed line-by-line with bounded memory.
4. **Graceful degradation.** If specific parsing fails or no parser matches, fall back to generic. Never crash, never refuse to process a file.
5. **No LLM in the parser layer.** Parsing is deterministic. LLM enrichment happens after, on templates, not on raw lines.
6. **Multi-tool flow aware.** A single file may contain output from multiple tools concatenated. Parsers can be switched mid-file.

### Assumptions

These are explicit, intentional v1 boundaries (audit A2, A3):

- **The log file is complete and immutable at the start of analysis.** The streaming pass (principle 3) reads top-to-bottom once; it does not tail or re-read. A file still being appended to by a running tool may yield a truncated final event or a partial last line. Live tail-following is out of scope for v1 and would require a different design (a v2 feature).
- **Log content is English.** The Innovus regexes and the generic severity-keyword scan key off English tokens (`ERROR`, `WARN`, `Note:`, …). EDA tools emit English in practice; a tool localized to another language would parse with degraded severity/stage detection (it would not crash — principle 4 still holds; it would silently fall back to lower-confidence generic events).

---

## 2. The `Event` Schema

The `Event` is the unit of output from the parser layer. Every downstream component (clusterer, RCA, chat, reports) consumes `Event` objects exclusively.

```python
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

class Severity(Enum):
    FATAL = "FATAL"     # tool died, unrecoverable
    ERROR = "ERROR"     # operation failed, may continue
    WARN  = "WARN"      # potential issue, operation continues
    INFO  = "INFO"      # progress / status
    NOTE  = "NOTE"      # advisory note (Synopsys "Note:")
    DEBUG = "DEBUG"     # verbose/debug output
    UNKNOWN = "UNKNOWN" # severity not determinable

@dataclass
class Event:
    # --- Location ---
    line_no: int                       # 1-indexed line in the original file
    line_span: tuple[int, int]         # (start_line, end_line); equal for single-line events

    # --- Raw ---
    raw_text: str                      # original text, possibly multi-line, unmodified

    # --- Provenance ---
    tool: str                          # "innovus" | "generic" | future tools
    tool_version: str | None           # extracted from banner if available
    parser_name: str                   # "InnovusParser" | "GenericParser"
    parser_confidence: float           # 0.0–1.0, how confident the parser is in this event

    # --- Time ---
    timestamp: datetime | None         # only if extractable from the line

    # --- Severity & ID ---
    severity: Severity                 # normalized
    severity_raw: str | None           # original token, e.g. "**ERROR", "Warning:"
    message_id: str | None             # e.g. "ENCSP-1100", "LNK-1" — None if absent

    # --- Context ---
    stage: str | None                  # current flow stage; None if outside any stage
    command_context: str | None        # last known active command/proc

    # --- Content ---
    body: str                          # message text with severity/ID stripped, trimmed

    # --- Enrichment (filled in later, not by parser) ---
    template_id: int | None = None     # assigned by Drain3 layer
    template_str: str | None = None    # the cluster template
    tags: set[str] = field(default_factory=set)  # parser-specific extra labels
```

### Schema invariants

- `line_no` and `line_span[0]` must be equal.
- `line_span[1] >= line_span[0]`.
- `raw_text` is byte-identical to the original file content for that span (preserving whitespace, etc.).
- `body` is the cleaned, semantically meaningful text; it should never include the severity prefix or message ID parentheses.
- `severity` is always set; if undeterminable, use `Severity.UNKNOWN`.
- `tool` is always set; never empty.
- `parser_confidence` reflects whether the parser found expected structure. A specific parser returning a fully-recognized event sets ~1.0; the generic parser typically sets ~0.5; ambiguous matches lower.

### Schema versioning

The schema is versioned. Any breaking change increments a `SCHEMA_VERSION` constant. SQLite storage tags rows with the schema version that produced them. v0.1 is the initial version.

---

## 3. The `Parser` Interface

Every parser implements the same abstract interface:

```python
from abc import ABC, abstractmethod
from typing import Iterator, Iterable
import re

class Parser(ABC):
    name: str                          # "InnovusParser", "GenericParser"
    tool: str                          # "innovus", "generic"

    @abstractmethod
    def detect(self, sample_lines: list[str]) -> float:
        """
        Inspect the first N lines of a file (or section) and return a confidence
        score in [0.0, 1.0] that this parser should handle this content.

        - 0.0  = definitely not this tool
        - 0.5  = ambiguous
        - 1.0  = strong signature match (banner, version string, etc.)

        Must not raise. Must not consume the iterator passed elsewhere.
        """

    @abstractmethod
    def parse(self, lines: Iterable[tuple[int, str]]) -> Iterator[Event]:
        """
        Consume an iterable of (line_no, raw_text) tuples and yield Event objects.

        Responsibilities:
          - Handle multi-line events (stack traces, continuations, tables)
          - Track current stage via stage_markers
          - Track current command_context
          - Normalize severity
          - Extract message_id
          - Set parser_confidence per event

        Must yield events in file order (by line_no).
        Must not buffer the entire input.
        """

    @abstractmethod
    def expected_completion_markers(self) -> list[str]:
        """
        Return regex patterns whose absence in a fully-processed file
        indicates premature termination or a crashed run.
        Used by post-parse analysis to detect "what's missing".
        """

    # Optional hooks with default implementations:
    def stage_markers(self) -> list[tuple[str, re.Pattern]]:
        """Return list of (stage_name, pattern) used to detect stage transitions."""
        return []

    def post_parse_summary(self) -> dict:
        """
        Called once after parse() is exhausted. Returns parser-specific
        summary info (e.g. stages seen, stages missing, version detected).
        """
        return {}
```

### Why this shape

- `detect()` returns a **score**, not a bool, so the registry can pick the highest-confidence parser when multiple match.
- `parse()` is a **generator**, enforcing streaming. The caller iterates, the parser yields. Memory stays bounded.
- `expected_completion_markers()` makes "what's missing" a first-class concern, not an afterthought.
- Default implementations on optional hooks mean a minimum parser only needs to implement `detect`, `parse`, and `expected_completion_markers`.

---

## 4. Tool Detection Algorithm

Tool detection happens before parsing and again at each suspected section boundary.

```
1. Read the first 500 lines of the file (or section) into memory.
   (Bounded — 500 lines * ~500 bytes avg = ~250 KB max.)

2. For each registered specific parser:
       score = parser.detect(sample_lines)

3. If max score >= 0.7:
       use that parser
   Elif max score >= 0.3:
       use that parser but emit a low-confidence warning
   Else:
       use the GenericParser fallback

4. Mid-file re-detection (multi-tool flows):
   - Watch for lines matching ANY known tool's banner pattern
     while parsing.
   - On match, finalize current section, run detection on next
     500 lines, switch parser if a different parser scores higher.
   - Each Event tags which parser produced it via parser_name and tool.
```

Detection signatures are owned by each parser. For Innovus, examples:

- Banner lines containing `cadence` + `innovus` + version (case-insensitive)
- `**INFO: (...)`, `**WARN: (...)`, `**ERROR: (...)` message patterns
- Tcl command prompts like `innovus 1>`
- Stage banners like `set_db ...` followed by recognized Innovus commands

A parser's `detect()` should look for **multiple weak signals** and combine them rather than relying on a single pattern, because logs may be truncated at the top.

---

## 5. The Innovus Parser (v1)

The first specific parser. This section documents its responsibilities, not implementation.

### 5.1 Severity normalization

| Raw token | Normalized `Severity` |
|---|---|
| `**FATAL`, `Fatal:` | `FATAL` |
| `**ERROR`, `Error:` | `ERROR` |
| `**WARN`, `**WARNING`, `Warning:` | `WARN` |
| `**INFO`, `Info:`, `Note:` | `INFO` |
| (no recognized prefix) | `UNKNOWN` |

### 5.2 Message ID extraction

Pattern: `\b([A-Z][A-Z0-9]{1,7}-\d{1,6})\b` near the start of the message body, typically immediately after the severity token, often inside parentheses.

Examples to handle:
- `**WARN: (ENCSP-1100): Net foo has no driver`
- `**ERROR: (IMPSP-2034): ...`

### 5.3 Stage detection

Innovus flow stages to track (initial list, extend as needed):

- `init` — design loaded, libraries linked
- `floorplan` — `floorPlan`, `loadFPlan`, `initialize_floorplan`
- `power_planning` — `addRing`, `addStripe`, `sroute`
- `placement` — `place_design`, `place_opt_design`
- `cts` — `ccopt_design`, `create_ccopt_clock_tree_spec`
- `routing` — `routeDesign`, `route_opt`
- `signoff` — `optDesign -postRoute`, `extractRC`, `timeDesign`

Stage markers are regex patterns matched against command lines and banner lines. The parser maintains a state variable for `current_stage` and updates it on transitions. Every emitted event gets tagged with the stage active at its line.

### 5.4 Multi-line event handling

Innovus produces several multi-line constructs that must be grouped into a single `Event`:

- **Continuation lines** — lines beginning with whitespace following a severity line are typically continuations of the same message. Group them into one Event with `line_span` covering all of them.
- **Tcl stack traces** — when an `**ERROR` is followed by lines starting with `    while executing` or `    invoked from within`, treat the whole trace as one Event.
- **ASCII tables** — timing reports and similar. The parser may emit these as a single Event with `tags={"table"}` or skip them in v1.

Multi-line grouping is bounded — if more than `MAX_CONTINUATION_LINES` (default 200) are consumed, terminate the event and start a new one to prevent runaway grouping.

### 5.5 Expected completion markers

Innovus runs typically end with patterns like:
- `Ending '...'  ...  CPU time:`
- `*** Cadence(R) Innovus(R) ... ending ...`
- A clean `exit` or `quit` command

The parser's `expected_completion_markers()` returns these patterns. Post-parse analysis checks whether any of them appeared; their absence indicates the run probably crashed or was killed.

### 5.6 Command context tracking

Innovus is Tcl-driven. The parser tracks the most recently issued command (lines matching Tcl invocation patterns, often echoed with a prompt like `innovus N>`) and tags subsequent events with `command_context` until a new command is seen.

---

## 6. The Generic (Fallback) Parser

Built on Drain3 + heuristics. Used when no specific parser matches with sufficient confidence.

### 6.1 Responsibilities

- Emit one Event per line (no multi-line grouping beyond trivial whitespace continuation).
- Detect severity via generic keyword scan: search for `ERROR`, `WARN`, `WARNING`, `FATAL`, `INFO`, `DEBUG`, `Error:`, `Warning:`, `Note:` near the start of the line.
- Detect message IDs via the generic pattern `\(([A-Z][A-Z0-9]+-\d+)\)`.
- Attempt timestamp parsing against a small list of common formats; fall back to `None`.
- Set `parser_confidence = 0.5` for any event where severity was clearly detected, `0.3` otherwise.
- Set `stage = None` and `command_context = None` (no flow knowledge).
- Set `tool = "generic"`.

### 6.2 What the generic parser does NOT do

- No stage detection.
- No "expected completion" knowledge — returns `[]`.
- No tool-specific multi-line grouping.
- No version detection.

This is by design. The generic parser is insurance, not a competitor to specific parsers. Its job is "extract something useful from any text log without lying about what it knows."

---

## 7. The Parser Registry

A simple module-level registry maps tool names to parser instances:

```python
PARSER_REGISTRY: dict[str, Parser] = {
    "innovus": InnovusParser(),
    # future: "genus", "dc", "pt", "vcs", ...
}

GENERIC_PARSER = GenericParser()

def select_parser(sample_lines: list[str]) -> tuple[Parser, float]:
    scores = [(p, p.detect(sample_lines)) for p in PARSER_REGISTRY.values()]
    best_parser, best_score = max(scores, key=lambda x: x[1], default=(None, 0.0))
    if best_score >= 0.3:
        return best_parser, best_score
    return GENERIC_PARSER, 0.5
```

Registry is import-time populated. Adding a new parser is a one-line registration plus the parser class.

---

## 8. Multi-Tool Flow Handling

A single file may contain concatenated output from multiple tools (e.g., a full RTL-to-GDS run script). The parser layer handles this by:

1. Detecting the initial tool from the first 500 lines.
2. While parsing, watching for **strong** signatures of other tools (banner lines, not just message-ID patterns, to avoid false positives).
3. On detection of a tool transition:
   - Finalize the current parser's state (flush any in-progress multi-line event).
   - Run detection on the next 500 lines.
   - If a different parser scores higher, switch.
4. Events from each section carry their own `tool` tag, so downstream queries can filter or group by tool.

Switching is a coarse-grained operation. We do not try to switch parsers within a single command's output. The minimum section size is implicitly the next 500 lines.

---

## 9. Error Handling & Robustness

- **Malformed lines:** never raise. Emit an `Event` with `severity=UNKNOWN`, `parser_confidence=0.0`, and the raw text. Downstream can filter these.
- **Encoding errors:** open files with `errors="replace"`. EDA logs are usually ASCII/UTF-8 but occasionally contain stray bytes.
- **Truncated files:** the last event is emitted on EOF even if its expected continuation never arrived. `post_parse_summary()` flags truncation.
- **Empty files / no events:** return an empty iterator from `parse()`. Downstream handles this case explicitly.

---

## 10. Performance Targets

For a Python implementation on commodity hardware:

- **Throughput:** ≥ 200,000 lines/sec for the Innovus parser, ≥ 100,000 lines/sec for the generic parser. A 5 GB log (~50M lines) should parse in under 5 minutes.
- **Memory:** ≤ 500 MB resident regardless of file size. Multi-line buffer bounded by `MAX_CONTINUATION_LINES`.
- **Regex strategy:** all patterns compiled once at parser construction. Anchored where possible. Avoid catastrophic backtracking patterns.

Performance is verified via a benchmark script that processes a known-size log and reports throughput. Regressions caught early.

---

## 11. Testing Strategy

Three test tiers:

1. **Unit tests per parser** — fixed input lines → expected Event output. Covers severity normalization, message-ID extraction, multi-line grouping.
2. **Integration tests on small fixture logs** — short (50–500 line) representative log snippets per tool, checked into the repo. Asserts on total events, stage distribution, expected completion detection.
3. **Property tests** — generated random log-ish input. Asserts: parser never raises, every event has valid invariants, line numbers are monotonic.

Fixtures live in `tests/fixtures/<tool>/`. Each fixture has a companion `.expected.json` describing what the parser should produce.

---

## 12. Out of Scope (for this doc)

- Drain3 clustering — happens *after* parsing, consumes `Event` stream.
- SQLite/Chroma storage — separate doc.
- RCA pipeline.
- Chat interface.
- Ollama prompts.
- The message-ID knowledge base.

These all depend on the `Event` contract defined here but do not affect parser design.

---

## 13. Open Questions

1. Should we extract Innovus timing report tables as structured data, or treat them as opaque multi-line events in v1? **Tentative answer:** opaque in v1, tag with `"table"`, structured extraction later.
2. Do we need a configuration file for parser parameters (max continuation lines, etc.) or are constants in code sufficient for v1? **Tentative answer:** constants for v1, config file when the second parser is added.
3. How do we handle in-house wrapper scripts that prepend timestamps or prefixes to every line? ~~**Tentative answer:** out of scope for v1; add a pre-processing layer later if needed.~~ **Resolved:** real `logv*` captures prefix every line with `[MM/DD HH:MM:SS  Ns] `. Implemented in `InnovusParser` (not a separate layer) as a per-line prefix strip: content is analysed prefix-free while `raw_text` keeps the original bytes (§2 invariant), and the wrapper time is reconstructed into `Event.timestamp` once the run year is known from the `Date:` banner (the year is never fabricated). Command echo also generalized to the real `<CMD> …` form alongside `innovus N>`, and stage markers to real camelCase commands.
4. Should `command_context` track only the most recent command, or maintain a small stack (for nested procs)? **Tentative answer:** most recent only in v1; revisit if RCA quality suffers.

---

## 14. Acceptance Criteria for the Parser Layer

The parser layer is "done" for v1 when:

- [ ] `Event` dataclass and `Severity` enum are implemented and frozen.
- [ ] `Parser` ABC is implemented.
- [ ] `InnovusParser` passes its unit and integration tests.
- [ ] `GenericParser` passes its unit and integration tests.
- [ ] Tool detection correctly identifies Innovus vs unknown on a held-out fixture set.
- [ ] Throughput benchmark hits targets in §10.
- [ ] Multi-tool flow test (Innovus log concatenated with a non-Innovus log) demonstrates parser switching.
- [ ] A driver script can parse a real (or realistic) Innovus log end-to-end without crashing and produce a sensible event stream.

Only then do we move on to Drain3 integration, storage, RCA, and chat.
