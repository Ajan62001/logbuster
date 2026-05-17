"""GenericParser — §6 of parser_design.md.

Drain3-based clustering is explicitly §12 out of scope and happens *after*
parsing; the fallback parser itself stays pure-stdlib heuristics. Its job is
"extract something useful from any text log without lying about what it
knows": no stage detection, no completion knowledge, no version detection.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Iterable, Iterator

from ..base import Parser
from ..schema import Event, Severity

# Trivial whitespace-continuation grouping only (§6.1); bounded.
GENERIC_MAX_CONTINUATION = 50

# §6.1 generic severity keyword scan, anchored near the start of the line.
_SEV_RE = re.compile(
    r"^\s*(?:[\[\(<]?\s*)?(?:\*{0,2})"
    r"(?P<tok>FATAL|ERROR|WARNING|WARN|INFO|DEBUG"
    r"|Fatal|Error|Warning|Info|Note|Debug)\b\s*:?",
)
_SEV_MAP = {
    "FATAL": Severity.FATAL, "Fatal": Severity.FATAL,
    "ERROR": Severity.ERROR, "Error": Severity.ERROR,
    "WARNING": Severity.WARN, "WARN": Severity.WARN, "Warning": Severity.WARN,
    "INFO": Severity.INFO, "Info": Severity.INFO,
    "DEBUG": Severity.DEBUG, "Debug": Severity.DEBUG,
    "Note": Severity.NOTE,   # Synopsys-style advisory note
}

# §6.1 generic message-id pattern.
_MSGID_RE = re.compile(r"\(([A-Z][A-Z0-9]+-\d+)\)")

# §6.1 small list of common timestamp formats.
_TS_FORMATS = [
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%d-%b-%Y %H:%M:%S",
    "%a %b %d %H:%M:%S %Y",
    "%b %d %H:%M:%S",
]
# Prefilter so we only run strptime on a plausible leading substring.
_TS_CAND_RE = re.compile(
    r"^\s*[\[\(]?\s*("
    r"\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}"
    r"|\d{2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2}:\d{2}"
    r"|[A-Za-z]{3} [A-Za-z]{3} +\d{1,2} \d{2}:\d{2}:\d{2} \d{4}"
    r"|[A-Za-z]{3} +\d{1,2} \d{2}:\d{2}:\d{2}"
    r")"
)


def _parse_ts(text: str) -> datetime | None:
    m = _TS_CAND_RE.match(text)
    if not m:
        return None
    cand = m.group(1)
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(cand, fmt)
        except ValueError:
            continue
    return None


class GenericParser(Parser):
    name = "GenericParser"
    tool = "generic"

    def __init__(self) -> None:
        self._events = 0
        self._truncated = False

    def detect(self, sample_lines: list[str]) -> float:
        # The fallback is never chosen via detect() — the registry routes to
        # it explicitly (§7). It always declines so it can't outscore a
        # specific parser.
        return 0.0

    def expected_completion_markers(self) -> list[str]:
        # §6.2: the generic parser has no "expected completion" knowledge.
        return []

    @staticmethod
    def _is_continuation(text: str) -> bool:
        return bool(text) and text.strip() != "" and text[0] in (" ", "\t")

    def parse(self, lines: Iterable[tuple[int, str]]) -> Iterator[Event]:
        self._events = 0
        self._truncated = False
        it = iter(lines)
        pending: tuple[int, str] | None = None

        while True:
            if pending is not None:
                ln, text = pending
                pending = None
            else:
                try:
                    ln, text = next(it)
                except StopIteration:
                    break
            if text.strip() == "":
                continue

            m = _SEV_RE.match(text)
            if m:
                tok = m.group("tok")
                severity = _SEV_MAP[tok]
                sev_raw = m.group(0).strip()
                body = text[m.end():].lstrip(" \t:")
            else:
                severity = Severity.UNKNOWN
                sev_raw = None
                body = text.strip()

            mid_m = _MSGID_RE.search(text[:160])
            mid = mid_m.group(1) if mid_m else None
            if mid:
                body = re.sub(r"\(" + re.escape(mid) + r"\)\s*:?\s*", "",
                              body, count=1).strip()

            ts = _parse_ts(text)

            span = [text]
            start, end = ln, ln
            consumed = 1
            while consumed < GENERIC_MAX_CONTINUATION:
                try:
                    nln, ntext = next(it)
                except StopIteration:
                    break
                if self._is_continuation(ntext):
                    span.append(ntext)
                    end = nln
                    consumed += 1
                    continue
                pending = (nln, ntext)
                break

            # §6.1 confidence: 0.5 when severity was clearly detected.
            conf = 0.5 if severity is not Severity.UNKNOWN else 0.3

            self._events += 1
            yield Event(
                line_no=start,
                line_span=(start, end),
                raw_text="\n".join(span),
                tool=self.tool,
                tool_version=None,           # §6.2: no version detection
                parser_name=self.name,
                parser_confidence=conf,
                timestamp=ts,
                severity=severity,
                severity_raw=sev_raw,
                message_id=mid,
                stage=None,                  # §6.1: no flow knowledge
                command_context=None,
                body=body,
            )

    def post_parse_summary(self) -> dict:
        return {
            "tool": self.tool,
            "events": self._events,
            "version": None,
        }
