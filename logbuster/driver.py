"""Streaming file driver with multi-tool sectioning — §4, §8, §9.

Never loads the whole file. Picks a parser from the first sample, then
watches for strong foreign banners and switches parser at section
boundaries, finalizing the current parser's in-progress event first.
"""

from __future__ import annotations

import re
from collections import deque
from typing import Iterator

from .base import Parser
from .registry import GENERIC_PARSER, PARSER_REGISTRY, select_parser
from .schema import Event

SAMPLE_SIZE = 500  # §4: bounded detection window.


def iter_file_lines(path: str) -> Iterator[tuple[int, str]]:
    """Yield (1-indexed line_no, text). §9: errors='replace' for stray bytes.

    A single trailing newline (and a preceding CR) is removed; all other
    whitespace is preserved so ``raw_text`` stays faithful to the source.
    """
    with open(path, "r", errors="replace") as f:
        for i, line in enumerate(f, 1):
            if line.endswith("\n"):
                line = line[:-1]
            if line.endswith("\r"):
                line = line[:-1]
            yield i, line


class _PeekableStream:
    """Line stream with bounded look-ahead buffering."""

    def __init__(self, src: Iterator[tuple[int, str]]) -> None:
        self._src = src
        self._buf: deque[tuple[int, str]] = deque()
        self._eof = False

    def _fill_to(self, n: int) -> None:
        while not self._eof and len(self._buf) < n:
            try:
                self._buf.append(next(self._src))
            except StopIteration:
                self._eof = True

    def peek(self, n: int) -> list[str]:
        self._fill_to(n)
        return [t for _, t in list(self._buf)[:n]]

    def peek_one(self) -> tuple[int, str] | None:
        self._fill_to(1)
        return self._buf[0] if self._buf else None

    def next(self) -> tuple[int, str]:
        self._fill_to(1)
        if not self._buf:
            raise StopIteration
        return self._buf.popleft()

    def empty(self) -> bool:
        self._fill_to(1)
        return not self._buf


def _foreign_patterns(current_tool: str) -> list[re.Pattern]:
    pats: list[re.Pattern] = []
    for tool, parser in PARSER_REGISTRY.items():
        if tool != current_tool:
            pats.extend(parser.strong_signature_patterns())
    return pats


def _section_iter(stream: _PeekableStream,
                   foreign: list[re.Pattern]) -> Iterator[tuple[int, str]]:
    """Yield lines until EOF or a strong foreign banner (left unconsumed).

    Always yields at least one line so the driver makes progress and the
    boundary line lands in the next detection sample.
    """
    first = True
    while True:
        nxt = stream.peek_one()
        if nxt is None:
            return
        if not first and any(p.search(nxt[1]) for p in foreign):
            return  # boundary: leave this line for the next section's sample
        first = False
        yield stream.next()


class FileParser:
    """Parses a file end-to-end, exposing the event stream plus per-section
    provenance and aggregated summaries."""

    def __init__(self, path: str, sample_size: int = SAMPLE_SIZE) -> None:
        self.path = path
        self.sample_size = sample_size
        self.sections: list[dict] = []

    def events(self) -> Iterator[Event]:
        stream = _PeekableStream(iter_file_lines(self.path))
        if stream.empty():
            return  # §9: empty file → empty iterator
        parser, score, low_conf = select_parser(
            stream.peek(self.sample_size)
        )

        while not stream.empty():
            section = _section_iter(stream, _foreign_patterns(parser.tool))
            start_line: int | None = None
            end_line = 0
            count = 0
            for ev in parser.parse(section):
                if start_line is None:
                    start_line = ev.line_no
                end_line = max(end_line, ev.line_span[1])
                count += 1
                yield ev

            self.sections.append({
                "tool": parser.tool,
                "parser": parser.name,
                "detect_score": round(score, 3),
                "low_confidence": low_conf,
                "line_range": (start_line, end_line) if start_line else None,
                "events": count,
                "summary": parser.post_parse_summary(),
            })

            if stream.empty():
                break
            parser, score, low_conf = select_parser(
                stream.peek(self.sample_size)
            )

    def summary(self) -> dict:
        """Aggregate view; valid after ``events`` has been fully consumed."""
        total = sum(s["events"] for s in self.sections)
        tools = sorted({s["tool"] for s in self.sections})
        any_innovus = any(s["tool"] == "innovus" for s in self.sections)
        crashed = any(
            s["summary"].get("likely_crashed") for s in self.sections
            if s["tool"] != "generic"
        )
        return {
            "path": self.path,
            "total_events": total,
            "tools": tools,
            "sections": self.sections,
            "multi_tool": len(self.sections) > 1,
            "likely_crashed": crashed if any_innovus else None,
        }


def parse_file(path: str) -> Iterator[Event]:
    """Convenience: stream Events for a file (provenance via FileParser)."""
    yield from FileParser(path).events()


def analyze_file(path: str) -> dict:
    """Parse fully (bounded memory — events are counted, not retained) and
    return the aggregated summary."""
    fp = FileParser(path)
    for _ in fp.events():
        pass
    return fp.summary()
