# Log Agent — Enrichment Layer Design

**Status:** Draft v0.1
**Scope:** The enrichment layer — per-template LLM classification that produces structured semantic labels on top of the deterministic clustering output. Covers triage, batching, prompt design, output validation, caching, and failure handling.
**Out of scope:** Root-cause analysis (that's the Analysis layer). Knowledge base lookups (Analysis layer). The actual SQL for caching (Storage layer).
**Goal:** Define the first LLM interaction point in the system carefully enough that we can reason about its cost, correctness, and failure modes before any code is written.

---

## 1. What This Layer Does

The enrichment layer takes the `Template` catalog produced by clustering and, for each template, asks the LLM to produce a small set of **structured labels**:

- A *confirmed* severity (the parser's severity is a hint, not the truth — `**INFO` lines sometimes carry warnings, error templates sometimes describe recoverable conditions).
- A *semantic category* from a fixed enum.
- A *one-sentence description* in plain English.
- A *root-cause-indicator* flag — does this template look like the kind of thing that initiates a cascade?

That's it. Four fields per template. No reasoning, no neighbor inspection, no hypothesis generation. **The enrichment layer is a classifier, not a detective.**

---

## 2. Design Principles

1. **Per-template, never per-event.** Clustering exists so the LLM sees thousands of unique patterns, not millions of near-duplicates. Enriching individual events is forbidden.
2. **Triage aggressively.** With thousands of templates and seconds-per-call latency, enriching all of them is impractical. We triage: enrich what matters, skip what doesn't, mark the difference.
3. **Batch when safe.** Multiple templates per LLM call when their classifications are independent. Reduces total latency 5-10×.
4. **Validate everything.** Every LLM output is parsed against a strict schema. Malformed output is retried, then dropped. Schema failures never propagate.
5. **Cache by content hash.** Templates with identical text get identical enrichments for the same model. A second run on a similar log is nearly free.
6. **Bounded vocabulary.** Free-text fields are length-capped. Enum fields use fixed values. The LLM cannot invent new categories or write essays.
7. **Failure is a state, not an exception.** A template that couldn't be enriched is marked as `enrichment_status = "failed"`, not absent or null. Downstream knows the difference.

---

## 3. The `Enrichment` Schema

The output of this layer is a per-template enrichment record:

```python
from dataclasses import dataclass
from enum import Enum
from datetime import datetime

class SemanticCategory(Enum):
    SYNTAX_ERROR        = "syntax_error"          # Tcl/script parse failures
    CONSTRAINT_MISSING  = "constraint_missing"    # SDC, timing, design rules
    CONSTRAINT_VIOLATION= "constraint_violation"  # constraints exist but unmet
    RESOURCE_ERROR      = "resource_error"        # memory, disk, license
    LIBRARY_ISSUE       = "library_issue"         # tech libs, references, links
    CONVERGENCE_FAILURE = "convergence_failure"   # iterative algorithm didn't converge
    DRC_VIOLATION       = "drc_violation"         # design rule check
    CONNECTIVITY_ISSUE  = "connectivity_issue"    # nets, drivers, loads
    TIMING_VIOLATION    = "timing_violation"      # setup/hold/slack
    POWER_ISSUE         = "power_issue"           # IR drop, EM, power planning
    CONFIG_ISSUE        = "config_issue"          # bad tool settings, switches
    PROGRESS            = "progress"              # informational progress
    SUMMARY             = "summary"               # end-of-stage stats
    BANNER              = "banner"                # tool banner, command echo
    UNKNOWN             = "unknown"               # LLM couldn't classify

class EnrichmentStatus(Enum):
    OK            = "ok"             # enriched successfully
    SKIPPED       = "skipped"        # triage said don't enrich
    FAILED        = "failed"         # LLM error or schema violation
    CACHED        = "cached"         # served from cache

@dataclass
class Enrichment:
    template_id: int
    status: EnrichmentStatus
    
    # Filled when status == OK or CACHED
    confirmed_severity: str | None        # one of Severity enum values
    semantic_category: SemanticCategory | None
    description: str | None               # ≤ 200 chars, plain English
    is_root_cause_indicator: bool | None  # likely cascade-initiator?
    
    # Provenance
    model_name: str                       # "qwen2.5:7b-instruct"
    prompt_version: str                   # "v1"
    enriched_at: datetime
    cache_hit: bool
    
    # Failure detail (filled when status == FAILED)
    failure_reason: str | None
```

### Schema invariants

- If `status == OK` or `CACHED`: all four enrichment fields are non-null.
- If `status == SKIPPED` or `FAILED`: all four enrichment fields are null; `failure_reason` is set for FAILED.
- `description` is ≤ 200 characters. Truncate at the LLM output boundary, do not let downstream see longer strings.
- `confirmed_severity` is one of the parser `Severity` enum values **excluding** the parser-only `UNKNOWN` sentinel — i.e. the six committed severities `FATAL, ERROR, WARN, INFO, NOTE, DEBUG` (this is `ALLOWED_SEVERITIES` in code, and exactly the list the §6.2 prompt offers). The LLM must commit to a real severity; it may not echo `UNKNOWN`. Anything else is a schema violation → FAILED.
- `semantic_category` is one of the `SemanticCategory` enum values. Anything else is a schema violation → FAILED.

---

## 4. Triage: Which Templates Get Enriched

Not every template warrants an LLM call. The triage rules, applied in order:

### 4.1 Always enrich

- All templates where parser severity is `FATAL` or `ERROR`.
- All templates where parser severity is `WARN` *and* `event_count >= warn_count_threshold` (default: 10).
- Templates with a `message_id` that does not appear in the knowledge base (these are candidates for KB enrichment).
- Templates flagged `is_high_volume` (count > 1000) regardless of severity.

### 4.2 Skip by default

- Templates where parser severity is `INFO`, `DEBUG`, or `NOTE` *and* `event_count` is below threshold.
- Templates classified by the parser as `tags={"banner"}` or `tags={"table"}`.
- Templates with extremely short `template_str` (< 10 chars after masking) — likely noise.

### 4.3 Triage outcome

Every template gets an `Enrichment` record. Skipped ones have `status = SKIPPED`. This makes "skipped" visible to downstream layers and queryable, rather than being a silent absence.

### 4.4 Override

A `--enrich-all` CLI flag bypasses triage, useful for testing or when the user has time. A `--enrich-none` flag skips the entire layer, useful for quick parses where only deterministic output is needed.

### 4.5 Expected volume

For a typical Innovus log:
- Total templates: ~2K-10K
- Templates passing triage: ~100-500 (most logs have a long tail of one-off informational templates)
- At 10 templates per batched call and 5 sec/call: 50-250 seconds of LLM time
- Cached re-runs: near-zero

This is the budget envelope the design is built around.

---

## 5. Batching

Multiple templates per LLM call, with the model returning a JSON array of classifications.

### 5.1 Batch size

Default: **10 templates per call**.

Tradeoffs:
- Larger batches → fewer calls → faster overall, but bigger prompts and more output to parse.
- Smaller batches → more reliable JSON output from small models, easier to retry individual failures.
- 10 is the sweet spot for `qwen2.5:7b-instruct` based on the design's prompt size budget (see §6.3).
- For `llama3.2:3b`, drop to 5.

### 5.2 Batch composition

Templates are grouped into batches by tool. A batch never mixes templates from different tools — the LLM gets a coherent context.

Within a tool, batches are ordered by priority: highest-severity and highest-count templates first. If the LLM call budget is exhausted partway through, the most important enrichments are already done.

### 5.3 Partial failure within a batch

If the LLM returns valid JSON but only 7 of 10 classifications are well-formed:
- The 7 valid ones become `Enrichment` records with `status = OK`.
- The 3 invalid ones go back into a retry queue, processed individually (batch of 1) on a second pass.
- If the individual retry also fails: `status = FAILED`, `failure_reason` captures what was malformed.

### 5.4 Whole-batch failure

If the LLM returns invalid JSON for the whole batch:
- Retry once with the same batch and a stricter "Respond with valid JSON only, no preamble" instruction prepended.
- If still invalid: split the batch in half and retry each half.
- If still invalid at batch size 1: mark each template `FAILED`.

This is exponential graceful degradation — wide failures get narrower until they isolate the problem template.

---

## 6. Prompt Design

This is the part that determines whether the layer works at all on small models.

### 6.1 The prompt shape

A single enrichment prompt has four parts:

```
[SYSTEM]  Role + output contract + category definitions
[CONTEXT] Tool name, parser severity hint, count
[INPUT]   List of templates with stable IDs
[FORMAT]  Strict JSON schema with one-shot example
```

The contract: the model receives `N` templates and must return a JSON array of `N` classification objects.

### 6.2 Example prompt (illustrative, not final)

```
You are an EDA log analyst. Classify each log template below.

OUTPUT FORMAT — return a JSON array of N objects, one per input template, in the same order. Each object must have exactly these fields:

  - "id": integer matching the input id
  - "severity": one of ["FATAL", "ERROR", "WARN", "INFO", "NOTE", "DEBUG"]
  - "category": one of ["syntax_error", "constraint_missing", "constraint_violation", 
                        "resource_error", "library_issue", "convergence_failure",
                        "drc_violation", "connectivity_issue", "timing_violation",
                        "power_issue", "config_issue", "progress", "summary",
                        "banner", "unknown"]
  - "description": plain English, ≤ 200 chars, what this template means
  - "root_cause_indicator": true if this looks like a likely starting point
                            for a cascade of errors; false otherwise

Return ONLY the JSON array. No preamble, no explanation, no markdown fences.

EXAMPLE INPUT:
  Tool: innovus
  Templates:
    {"id": 1, "parser_severity": "ERROR", "count": 45201, 
     "template": "Net <NET> has DRC violation: <STR>"}

EXAMPLE OUTPUT:
  [{"id": 1, "severity": "ERROR", "category": "drc_violation",
    "description": "A net violates a design rule check during routing.",
    "root_cause_indicator": false}]

ACTUAL INPUT:
  Tool: innovus
  Templates:
    {"id": 447, "parser_severity": "WARN", "count": 8847,
     "template": "Net <NET> has unconstrained timing path"}
    {"id": 502, "parser_severity": "ERROR", "count": 1,
     "template": "Cannot read library file <PATH>"}
    ...

ACTUAL OUTPUT:
```

The structure is deliberately:
- **One-shot example** in the prompt (small models benefit enormously).
- **Field-by-field specification** rather than free description.
- **Enum values listed explicitly** so the model doesn't invent new ones.
- **No CoT request.** We don't want explanations — we want classifications.

### 6.3 Token budget

For batch of 10 templates with `qwen2.5:7b-instruct`:
- System + format + example: ~800 tokens
- 10 templates × ~50 tokens each: ~500 tokens
- Expected output: ~600 tokens
- Total: ~1900 tokens. Well within the 5000-token budget from the agent doc.

For batch of 5 with `llama3.2:3b`:
- Reduced category list (we may trim to the most common 8 categories): ~600 tokens
- 5 templates × ~50 tokens: ~250 tokens
- Output: ~300 tokens
- Total: ~1150 tokens. Comfortable.

### 6.4 Prompt versioning

The system prompt and format are versioned (`prompt_version = "v1"`). The cache key includes this version. Changing the prompt invalidates the cache automatically.

### 6.5 Temperature

Default `temperature = 0.1`. Classification wants determinism. The cache benefits from low temperature too — same prompt should ideally produce the same output.

---

## 7. Output Validation

Every LLM response goes through a validation pipeline before becoming an `Enrichment` record.

### 7.1 Validation steps

1. **Strip wrappers.** Some models add ``` ```json ... ``` ``` fences despite instructions. Strip them.
2. **Parse as JSON.** If parse fails → record raw output, queue for retry.
3. **Verify array structure.** Must be an array of objects.
4. **Verify count.** Array length must equal input batch size. Mismatch → retry batch.
5. **Verify each object has required fields.** Missing field → that template gets retried individually.
6. **Verify enum values.** `severity` and `category` must be in the allowed sets. Invalid → that template gets retried.
7. **Verify length bounds.** `description` truncated to 200 chars if over.
8. **Verify types.** `root_cause_indicator` must be bool, `id` must be int matching an input id.

### 7.2 What validation does NOT do

- Does **not** verify correctness of the classification (no second LLM call to fact-check).
- Does **not** cross-reference against knowledge base (that's Analysis layer's job).
- Does **not** check description quality beyond length.

Validation is structural. Quality is the model's problem, surfaced via the `confidence` chain in downstream layers.

---

## 8. Caching

The single most important optimization.

### 8.1 Cache key

```
cache_key = sha256(
    template_str
    + "|" + model_name
    + "|" + prompt_version
    + "|" + tool
)
```

The cache is keyed on the masked template string, not the raw events. Two different events that produce the same template share a cache entry.

### 8.2 Cache storage

- Per-model cache files in `~/.logagent/enrichment_cache/<model_name>.sqlite`.
- Schema: `(cache_key TEXT PRIMARY KEY, enrichment_json TEXT, created_at TIMESTAMP)`.
- No expiration by default. Cache entries are stable — a template that means "DRC violation" today means it tomorrow.

### 8.3 Cache lookup

Before any LLM call, every template's cache key is computed and the cache checked. Cache hits skip the LLM call entirely and produce `status = CACHED`.

### 8.4 Cache population

Successful enrichments (status `OK`) are written to cache. Failed and skipped enrichments are not cached — they should be retried on future runs.

### 8.5 Cache invalidation

- Changing `prompt_version` invalidates all entries with the old version (different key).
- Changing the model invalidates that model's cache (different key).
- Manual: `logagent cache clear --layer enrichment`.
- No automatic time-based expiration.

### 8.6 Expected cache hit rate

On a re-run of the same log: ~100% (assuming Drain3 tree was preserved).
On a similar log from the same tool/version: 60-90% — most templates repeat across runs of the same flow.
On a fresh log from a new tool: ~0% — every template is novel.

This is why caching matters disproportionately for production usage. The first run is slow; everything after is fast.

---

## 9. Configuration

```toml
[enrichment]
enabled = true                          # master switch
prompt_version = "v1"

[enrichment.triage]
warn_count_threshold = 10               # WARN templates below this count are skipped
high_volume_threshold = 1000            # always enrich above this count
min_template_str_length = 10            # skip templates shorter than this

[enrichment.batching]
default_batch_size = 10
batch_size_by_model = { "llama3.2:3b" = 5, "qwen2.5:7b-instruct" = 10, "phi3:mini" = 5 }
max_retries_per_batch = 2

[enrichment.llm]
temperature = 0.1
timeout_seconds = 30
max_tokens_per_call = 2000

[enrichment.cache]
path = "~/.logagent/enrichment_cache/"
```

---

## 10. Failure Modes

| Failure | Detection | Handling |
|---|---|---|
| LLM service unreachable | Connection error | Whole layer fails gracefully: all unenriched templates marked SKIPPED with reason "service unavailable". Pipeline continues. |
| LLM timeout on a batch | Per-call timer | Split batch in half, retry. At batch size 1, mark FAILED. |
| Invalid JSON output | Parse error | Retry once with stricter wrapper. Then split. Then individual retry. Then FAILED. |
| Schema violation (bad enum) | Validation step | Retry that template individually. Then FAILED. |
| Description over length | Validation step | Truncate silently to 200 chars. Not a failure. |
| Output array length mismatch | Validation step | Retry whole batch once. Then split. |
| Model produces empty response | Validation step | Same as invalid JSON: retry → split → individual → FAILED. |
| Cache file corrupt | Cache lookup error | Log warning, ignore cache for this run, do not crash. |
| Out-of-memory on the LLM service | Connection error or timeout | Same as service unreachable — graceful degradation. |

The principle, again: **non-fatal failures degrade quality; they do not crash the pipeline.**

---

## 11. Interaction With Other Layers

| Layer | Reads from Enrichment | Writes to Enrichment |
|---|---|---|
| Clustering | — | Provides Template catalog |
| Storage | Persists Enrichment records | — |
| Analysis | Uses `is_root_cause_indicator`, `semantic_category`, `description` to seed and contextualize investigations | — |
| Retrieval | Uses `description` and `semantic_category` for search filtering | — |
| Interaction | Displays enrichment in reports and chat | — |

The layer is one-directional: clustering → enrichment → everything else. No cycles.

---

## 12. Performance Targets

- **Throughput:** ~10 templates/second on `qwen2.5:7b-instruct`, ~5/second on `llama3.2:3b`, with batching.
- **First-run cost:** for a typical Innovus log with ~300 enrichment-worthy templates: 30-60 seconds with batching.
- **Cached-run cost:** < 5 seconds for cache lookups alone.
- **Memory:** negligible beyond the LLM client; this layer has no large in-memory state.

A 30-60 second first-run cost is the price of going from "structured logs" to "structured logs with semantic labels." This is the budget envelope we've designed for.

---

## 13. Open Questions

1. **Should `description` be in the user's language?** EDA users globally are usually English-comfortable, but international teams may want translations. *Tentative:* English-only in v1.
2. **Should we re-enrich on demand?** A user might say "this category is wrong, classify it again" in chat. *Tentative:* yes, via a CLI command in v2; v1 trusts the cache.
3. **Should `is_root_cause_indicator` be a continuous score instead of bool?** Bool is cleaner for filtering, but a 0.0-1.0 score is more informative. *Tentative:* bool in v1; revisit if Analysis layer needs ranking.
4. **Should we ask the LLM for confidence per classification?** Adds an output field but lets downstream weight findings. *Tentative:* no — small models produce poorly-calibrated confidence; it'd add noise.
5. **Should category enum be tool-specific?** Innovus has different concerns from VCS. *Tentative:* keep it shared across EDA tools for v1; specialize if categories don't fit a future tool well.

---

## 14. Acceptance Criteria

The enrichment layer is "done" for v1 when:

- [ ] `Enrichment`, `SemanticCategory`, `EnrichmentStatus` dataclasses/enums implemented and frozen.
- [ ] Triage rules from §4 implemented and tested.
- [ ] Batching from §5 implemented including partial-failure handling.
- [ ] The prompt from §6 is finalized, versioned, and produces valid output on a held-out test set.
- [ ] Output validation pipeline from §7 passes all malformed-input test cases.
- [ ] Cache from §8 functions correctly, including hit/miss accounting in audit log.
- [ ] All 9 failure modes from §10 have passing tests.
- [ ] First-run performance target met on a benchmark Innovus log.
- [ ] Cached-run performance target met on the same log re-analyzed.
- [ ] Pipeline gracefully handles LLM service being down (no crash, all templates marked SKIPPED).
- [ ] `--enrich-all` and `--enrich-none` overrides work.
