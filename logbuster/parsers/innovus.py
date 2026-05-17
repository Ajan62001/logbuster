"""InnovusParser — §5 of parser_design.md.

A tool-specific parser for Cadence Innovus logs: severity normalization,
message-id extraction, flow-stage tracking, Tcl command context, and
multi-line grouping (continuations, stack traces, ASCII tables).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Iterable, Iterator

from ..base import Parser
from ..schema import Event, Severity

# §5.4: bound multi-line grouping so a runaway block can't blow memory.
MAX_CONTINUATION_LINES = 200

# §5.1 severity normalization table.
_SEVERITY_RE = re.compile(
    r"^\s*(?:"
    r"(?P<star>\*\*(?:FATAL|ERROR|WARNING|WARN|INFO))"
    r"|(?P<word>Fatal|Error|Warning|Info|Note)\s*:"
    r")",
)
_STAR_MAP = {
    "FATAL": Severity.FATAL,
    "ERROR": Severity.ERROR,
    "WARNING": Severity.WARN,
    "WARN": Severity.WARN,
    "INFO": Severity.INFO,
}
_WORD_MAP = {
    "Fatal": Severity.FATAL,
    "Error": Severity.ERROR,
    "Warning": Severity.WARN,
    "Info": Severity.INFO,
    "Note": Severity.INFO,   # §5.1: Innovus "Note:" normalizes to INFO
}

# §5.2 message-id pattern, e.g. (ENCSP-1100), IMPSP-2034.
_MSGID_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,7}-\d{1,6})\b")

# §5.6 command echo. Real Innovus logs echo Tcl commands as "<CMD> floorPlan
# ..."; interactive sessions use the "innovus 12> ..." prompt. Accept both.
_PROMPT_RE = re.compile(
    r"^\s*(?:innovus(?:\s+\d+)?>|<CMD>)\s*(?P<cmd>\S+)?"
)

# §13.3 wrapper-prefix layer. The "logv*" runs prefix every line with
# "[MM/DD HH:MM:SS   Ns] ". We strip it for content analysis but keep the
# original line in raw_text, and recover a timestamp from it once the run
# year is known (from the "Date:" banner).
# Capturing form (timestamp recovery) vs. a groupless fast form used on the
# hot look-ahead path where only the end offset is needed.
_WRAP_RE = re.compile(
    r"^\[(\d{2})/(\d{2}) (\d{2}):(\d{2}):(\d{2}) +\d+s\] ?"
)
_WRAP_FAST_RE = re.compile(r"^\[\d{2}/\d{2} \d{2}:\d{2}:\d{2} +\d+s\] ?")
_DATE_YEAR_RE = re.compile(
    r"(?i)\bdate:\s*\w{3}\s+\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+(\d{4})"
)

# Detection signals (§4).
_BANNER_RE = re.compile(
    r"(?i)cadence.*innovus.*?\bv?\d+\.\d+",
)
_BANNER_STRONG_RE = re.compile(
    r"(?i)\bcadence\b.*\binnovus\b",
)
# Prefer an explicit "Version:" token; only then fall back to a v-prefixed
# token on an Innovus line (the literal 'v' avoids matching "-r 0.9" args).
_VERSION_RE = re.compile(r"(?i)\bversion:\s*v?(\d+\.\d+[\w.\-]*)")
_VERSION_RE2 = re.compile(r"(?i)\binnovus\b[^\n]*?\bv(\d+\.\d+[\w.\-]*)")
_STAR_SEV_SCAN_RE = re.compile(r"\*\*(?:INFO|WARN|WARNING|ERROR|FATAL)\s*:")
_MSGID_PAREN_RE = re.compile(r"\([A-Z][A-Z0-9]{1,7}-\d{1,6}\)")

# §5.4 Tcl stack-trace continuation markers.
_TRACE_RE = re.compile(
    r"^\s+(?:while executing|invoked from within|\(procedure\b|\(\"[^\"]*\")"
)

# ASCII table rows: ruler lines or piped rows. Conservative on purpose.
_TABLE_RE = re.compile(r"^\s*(?:[+|]).*[+|]\s*$|^\s*[-=+]{8,}\s*$")

# §5.3 stage markers, matched against command and banner lines. Real
# Innovus commands are camelCase ("placeDesign"); the *_design snake forms
# are kept for the newer Stylus-style flow.
_STAGE_SPECS: list[tuple[str, str]] = [
    ("init", r"\b(?:init_design|loadWorkspace|read_mmmc|restoreDesign"
             r"|readNetlist|read_netlist|link_design)\b"),
    ("floorplan", r"\b(?:floorPlan|loadFPlan|initialize_floorplan"
                   r"|relativeFloorplan|defIn)\b"),
    ("power_planning", r"\b(?:addRing|addStripe|sroute|addWellTap"
                       r"|globalNetConnect)\b"),
    ("placement", r"\b(?:placeDesign|place_design|place_opt_design)\b"),
    ("cts", r"\b(?:clockDesign|ccopt_design|create_clock_tree_spec"
            r"|create_ccopt_clock_tree_spec)\b"),
    ("routing", r"\b(?:routeDesign|route_opt|trialRoute|globalDetailRoute"
                r"|globalRoute|detailRoute|nanoRoute)\b"),
    ("signoff", r"\b(?:optDesign|extractRC|timeDesign|verifyConnectivity"
                r"|verifyGeometry)\b"),
]

# §5.5 expected completion markers. The reliable run-end signal is the
# top-level 'Ending "Innovus" (totcpu=...)' line; a bare exit/quit also
# counts. Sub-stage 'Ending "..."' lines deliberately do NOT match.
_COMPLETION_MARKERS = [
    r'Ending\s+"Innovus"\s*\(',
    r"Ending\s+'.*?'.*CPU\s+time:",
    r"^\s*(?:exit|quit)\s*$",
]


class InnovusParser(Parser):
    name = "InnovusParser"
    tool = "innovus"

    def __init__(self) -> None:
        # §10: compile every pattern once at construction. The per-stage and
        # per-completion patterns are also fused into a single alternation
        # each, so the hot loop runs one search instead of 7 + 3.
        self._stage_res = [(n, re.compile(p)) for n, p in _STAGE_SPECS]
        self._stage_combined = re.compile(
            "|".join(f"(?P<{n}>{p})" for n, p in _STAGE_SPECS)
        )
        self._completion_res = [re.compile(p) for p in _COMPLETION_MARKERS]
        # Strip inline "(?i)" before fusing — a mid-expression flag is
        # deprecated; apply IGNORECASE to the whole combined pattern.
        self._completion_combined = re.compile(
            "|".join(f"(?:{p.replace('(?i)', '')})"
                     for p in _COMPLETION_MARKERS),
            re.IGNORECASE,
        )
        # Per-parse state (reset in parse()).
        self._reset_state()

    def _reset_state(self) -> None:
        self._current_stage: str | None = None
        self._command_context: str | None = None
        self._version: str | None = None
        self._stages_seen: set[str] = set()
        self._completion_seen = False
        self._events = 0
        self._truncated = False
        self._year: int | None = None  # run year, from the "Date:" banner

    # --- §4 detection ---------------------------------------------------

    def detect(self, sample_lines: list[str]) -> float:
        try:
            score = 0.0
            star_hits = 0
            saw_prompt = saw_msgid = saw_stage = saw_banner = False
            for line in sample_lines:
                if not saw_banner and _BANNER_STRONG_RE.search(line):
                    saw_banner = True
                if not saw_prompt and _PROMPT_RE.match(
                    self._wrap_content(line)
                ):
                    saw_prompt = True
                if _STAR_SEV_SCAN_RE.search(line):
                    star_hits += 1
                if not saw_msgid and _MSGID_PAREN_RE.search(line):
                    saw_msgid = True
                if not saw_stage:
                    for _, rx in self._stage_res:
                        if rx.search(line):
                            saw_stage = True
                            break
            if saw_banner:
                score += 0.6
            if saw_prompt:
                score += 0.3
            if star_hits >= 2:
                score += 0.3
            elif star_hits == 1:
                score += 0.15
            if saw_msgid:
                score += 0.1
            if saw_stage:
                score += 0.1
            return min(1.0, score)
        except Exception:
            # §3: detect() must never raise.
            return 0.0

    def strong_signature_patterns(self) -> list[re.Pattern]:
        # §8: only the banner is strong enough to flip a mid-file section.
        return [_BANNER_STRONG_RE]

    def stage_markers(self) -> list[tuple[str, re.Pattern]]:
        return list(self._stage_res)

    def expected_completion_markers(self) -> list[str]:
        return list(_COMPLETION_MARKERS)

    # --- helpers --------------------------------------------------------

    @staticmethod
    def _wrap_content(text: str) -> str:
        """Strip a recognized "[MM/DD HH:MM:SS Ns] " wrapper prefix (§13.3),
        returning just the content. Fast no-op on un-prefixed logs."""
        m = _WRAP_FAST_RE.match(text)
        return text[m.end():] if m is not None else text

    def _prep(self, lines: Iterable[tuple[int, str]]):
        """Strip the §13.3 wrapper prefix exactly once per physical line,
        yielding (line_no, raw_text, content, wrap_match_or_None). The
        timestamp is built lazily (``_ts``) only for lines that become
        events — never for skipped/continuation/blank lines."""
        for ln, text in lines:
            m = _WRAP_RE.match(text)
            if m is None:
                yield ln, text, text, None
            else:
                yield ln, text, text[m.end():], m

    def _ts(self, m) -> datetime | None:
        """Reconstruct the wrapper timestamp from a match, once the run year
        is known (from the "Date:" banner — never fabricate a year)."""
        if m is None or self._year is None:
            return None
        mo, d, hh, mm, ss = m.groups()
        try:
            return datetime(self._year, int(mo), int(d),
                            int(hh), int(mm), int(ss))
        except ValueError:
            return None

    def _update_context(self, text: str):
        """Update version / year / command_context / stage from one line's
        content (wrapper prefix already stripped by the caller).

        Returns the prompt match (or None) so the caller can reuse it.
        """
        if self._version is None:
            m = _VERSION_RE.search(text) or _VERSION_RE2.search(text)
            if m:
                self._version = m.group(1)
        if self._year is None:
            ym = _DATE_YEAR_RE.search(text)
            if ym:
                self._year = int(ym.group(1))
        pm = _PROMPT_RE.match(text)
        if pm and pm.group("cmd"):
            self._command_context = pm.group("cmd")
        # §5.3: stage markers are matched only against command and banner
        # lines. Gating here keeps the regex off the ~75% of lines that are
        # plain "**SEV:" messages — a major hot-loop win and *more* faithful
        # to the spec, not less.
        if pm is not None or self._is_banner_line(text):
            sm = self._stage_combined.search(text)
            if sm is not None:
                name = sm.lastgroup
                self._current_stage = name
                self._stages_seen.add(name)
        # Completion markers ("...CPU time:", "...ending", bare exit/quit)
        # never appear on message lines — cheap substring gate first.
        if not self._completion_seen and (
            "CPU time" in text or "nding" in text
            or "xit" in text or "uit" in text
        ) and self._completion_combined.search(text):
            self._completion_seen = True
        return pm

    @staticmethod
    def _is_banner_line(text: str) -> bool:
        # NB: "**WORD:" is a severity line, not a banner — only "***"/"#"
        # comment-style banners qualify, else the stage regex would run on
        # every severity line and defeat the §5.3 gating.
        if text[:1] == "#" or text[:3] == "***":
            return True
        s = text.lstrip()
        return s.startswith(
            ("Starting", "Ending", "Running", "Begin", "###")
        )

    @staticmethod
    def _classify(text: str) -> tuple[Severity, str | None]:
        m = _SEVERITY_RE.match(text)
        if not m:
            return Severity.UNKNOWN, None
        if m.group("star"):
            tok = m.group("star")
            return _STAR_MAP[tok[2:]], tok
        word = m.group("word")
        return _WORD_MAP[word], f"{word}:"

    @staticmethod
    def _strip_body(text: str, sev_raw: str | None,
                    msg_id: str | None) -> str:
        if sev_raw is None and msg_id is None:
            return text.strip()  # fast path: nothing to strip
        body = text
        if sev_raw:
            idx = body.find(sev_raw)
            if idx != -1:
                body = body[idx + len(sev_raw):]
        body = body.lstrip(" \t:")
        if msg_id:
            # Drop a leading "(MSGID)" if present — plain slicing, no
            # per-id regex compile/escape on the hot path.
            prefix = "(" + msg_id + ")"
            if body.startswith(prefix):
                body = body[len(prefix):].lstrip(" \t:")
        return body.strip()

    @staticmethod
    def _is_continuation(text: str) -> bool:
        if text == "" or text.strip() == "":
            return False
        if not (text[0] == " " or text[0] == "\t"):
            return False
        # An indented line that is itself a severity/prompt line starts a
        # new event rather than continuing the old one.
        if _SEVERITY_RE.match(text) or _PROMPT_RE.match(text.lstrip()):
            return _TRACE_RE.match(text) is not None
        return True

    # --- §3 parse -------------------------------------------------------

    def parse(self, lines: Iterable[tuple[int, str]]) -> Iterator[Event]:
        self._reset_state()
        # _prep strips the §13.3 wrapper exactly once per physical line and
        # carries (line_no, raw_text, content, timestamp) through, so the
        # hot loop never re-strips a look-ahead line.
        src = self._prep(iter(lines))
        pending = None  # a prepped 4-tuple, or None

        while True:
            if pending is not None:
                ln, text, content, wm = pending
                pending = None
            else:
                try:
                    ln, text, content, wm = next(src)
                except StopIteration:
                    break
            if not content or content.isspace():
                continue

            # ASCII table block → one opaque Event tagged "table" (§5.4/§13).
            if _TABLE_RE.match(content):
                span = [text]
                start, end = ln, ln
                consumed = 1
                while consumed < MAX_CONTINUATION_LINES:
                    try:
                        nln, ntext, nc, nwm = next(src)
                    except StopIteration:
                        break
                    if _TABLE_RE.match(nc) or (
                        nc and not nc.isspace() and nc[0] in (" ", "\t")
                    ):
                        span.append(ntext)
                        end = nln
                        consumed += 1
                        continue
                    pending = (nln, ntext, nc, nwm)
                    break
                self._events += 1
                yield self._table_event(start, end, span)
                continue

            pm = self._update_context(content)
            severity, sev_raw = self._classify(content)

            # §5.2: the id sits right after the severity token, near the
            # start of the message body. Only message-bearing lines carry
            # one, so gate the search on that — endpos avoids a slice.
            mid = None
            if sev_raw is not None or "(" in content:
                mm = _MSGID_RE.search(content, 0, 120)
                if mm:
                    mid = mm.group(1)

            span = [text]
            start, end = ln, ln
            is_trace = False
            consumed = 1
            while consumed < MAX_CONTINUATION_LINES:
                try:
                    nln, ntext, nc, nwm = next(src)
                except StopIteration:
                    break
                # Cheap indent pre-check: a column-0 line is a new event,
                # so skip the regex-bearing _is_continuation entirely.
                if nc and nc[0] in (" ", "\t"):
                    cont = self._is_continuation(nc)
                else:
                    cont = False
                if (not cont and is_trace
                        and nc.lstrip().startswith('"')
                        and not _PROMPT_RE.match(nc)
                        and not _SEVERITY_RE.match(nc)):
                    # Tcl traces echo the failing command at column 0,
                    # e.g. "place_design" between trace markers (§5.4).
                    cont = True
                if cont:
                    if _TRACE_RE.match(nc):
                        is_trace = True
                    span.append(ntext)
                    end = nln
                    consumed += 1
                    continue
                pending = (nln, ntext, nc, nwm)
                break
            else:
                # Hit the cap mid-group: flag possible runaway/truncation.
                self._truncated = True

            body = self._strip_body(content, sev_raw, mid)
            conf = self._confidence(severity, mid, pm is not None)
            tags = {"trace"} if is_trace else set()

            self._events += 1
            yield Event(
                line_no=start,
                line_span=(start, end),
                raw_text="\n".join(span) if end != start else text,
                tool=self.tool,
                tool_version=self._version,
                parser_name=self.name,
                parser_confidence=conf,
                timestamp=self._ts(wm),
                severity=severity,
                severity_raw=sev_raw,
                message_id=mid,
                stage=self._current_stage,
                command_context=self._command_context,
                body=body,
                tags=tags,
            )

    def _table_event(self, start: int, end: int,
                      span: list[str]) -> Event:
        if len(span) < 2:
            # A lone ruler line isn't a table; treat as a plain line.
            return Event(
                line_no=start, line_span=(start, start),
                raw_text=span[0], tool=self.tool,
                tool_version=self._version, parser_name=self.name,
                parser_confidence=0.6, timestamp=None,
                severity=Severity.UNKNOWN, severity_raw=None,
                message_id=None, stage=self._current_stage,
                command_context=self._command_context,
                body=self._wrap_content(span[0]).strip(),
            )
        return Event(
            line_no=start, line_span=(start, end),
            raw_text="\n".join(span), tool=self.tool,
            tool_version=self._version, parser_name=self.name,
            parser_confidence=0.6, timestamp=None,
            severity=Severity.UNKNOWN, severity_raw=None, message_id=None,
            stage=self._current_stage, command_context=self._command_context,
            body="", tags={"table"},
        )

    @staticmethod
    def _confidence(sev: Severity, mid: str | None,
                    is_prompt: bool) -> float:
        # §2: a fully-recognized specific-parser event is ~1.0.
        if sev is not Severity.UNKNOWN:
            return 1.0
        if mid is not None:
            return 0.8
        if is_prompt:
            return 0.9
        return 0.7

    def post_parse_summary(self) -> dict:
        all_stages = [n for n, _ in _STAGE_SPECS]
        return {
            "tool": self.tool,
            "version": self._version,
            "events": self._events,
            "stages_seen": sorted(self._stages_seen),
            "stages_missing": [s for s in all_stages
                               if s not in self._stages_seen],
            "completion_seen": self._completion_seen,
            # Run looks crashed/killed if no completion marker ever appeared.
            "likely_crashed": not self._completion_seen,
            "truncated": self._truncated,
        }
