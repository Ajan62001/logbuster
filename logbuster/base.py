"""The Parser interface — §3 of parser_design.md.

A minimum parser implements only ``detect``, ``parse`` and
``expected_completion_markers``. The optional hooks have working defaults.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Iterable, Iterator

from .schema import Event


class Parser(ABC):
    name: str   # "InnovusParser", "GenericParser"
    tool: str   # "innovus", "generic"

    @abstractmethod
    def detect(self, sample_lines: list[str]) -> float:
        """Confidence in [0.0, 1.0] that this parser should handle the content.

        0.0 = definitely not this tool, 0.5 = ambiguous, 1.0 = strong
        signature match. Must not raise. Must not consume any shared iterator.
        """

    @abstractmethod
    def parse(self, lines: Iterable[tuple[int, str]]) -> Iterator[Event]:
        """Consume (line_no, raw_text) tuples and yield Events in file order.

        Handles multi-line grouping, stage tracking, command context,
        severity normalization and message-id extraction. Must not buffer
        the entire input.
        """

    @abstractmethod
    def expected_completion_markers(self) -> list[str]:
        """Regex patterns whose absence indicates a premature/crashed run."""

    # --- Optional hooks with default implementations ---

    def stage_markers(self) -> list[tuple[str, re.Pattern]]:
        """(stage_name, compiled_pattern) pairs for stage-transition detection."""
        return []

    def strong_signature_patterns(self) -> list[re.Pattern]:
        """Compiled banner patterns strong enough to trigger a mid-file
        tool switch (§8). Deliberately narrower than ``detect`` — these must
        not false-positive on message bodies."""
        return []

    def post_parse_summary(self) -> dict:
        """Parser-specific summary, called once after ``parse`` is exhausted."""
        return {}
