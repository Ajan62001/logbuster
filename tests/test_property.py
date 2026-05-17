"""Property tests — §11 tier 3.

Generated log-ish input. Asserts: parser never raises, every event has
valid invariants, line numbers are monotonic. Pure-stdlib random so no
extra dependency.
"""

import random
import string

import pytest

from logbuster.parsers import GenericParser, InnovusParser
from logbuster.schema import validate_event

_FRAGMENTS = [
    "**ERROR: (ABC-123): something failed",
    "**WARN: (XY-9): a warning",
    "**INFO: progress update",
    "**FATAL: unrecoverable",
    "Warning: legacy form",
    "Note: an advisory",
    "innovus 12> place_design -effort high",
    "    while executing",
    '"place_design"',
    "    invoked from within",
    "    continuation line of text",
    "2024-03-11 09:15:02 INFO timestamped line",
    "",
    "   ",
    "a perfectly ordinary line of log text",
    "+---------+--------+",
    "| col a   | col b  |",
    "=================================",
]


def _random_lines(rng: random.Random, n: int) -> list[str]:
    out = []
    for _ in range(n):
        if rng.random() < 0.2:
            # A physical line never contains newlines — that's the parse()
            # input contract. Stray control bytes are fair game (§9).
            charset = (string.ascii_letters + string.digits
                       + string.punctuation + " \t\x00\x01\xff")
            junk = "".join(
                rng.choice(charset) for _ in range(rng.randint(0, 60))
            )
            out.append(junk)
        else:
            out.append(rng.choice(_FRAGMENTS))
    return out


@pytest.mark.parametrize("seed", range(25))
@pytest.mark.parametrize("ParserCls", [InnovusParser, GenericParser])
def test_parser_never_raises_invariants_hold(ParserCls, seed):
    rng = random.Random(seed)
    lines = _random_lines(rng, rng.randint(0, 300))
    numbered = list(enumerate(lines, 1))

    p = ParserCls()
    events = list(p.parse(numbered))  # must not raise

    last = 0
    for e in events:
        validate_event(e)
        assert e.line_no >= last  # monotonic, non-decreasing
        last = e.line_no
        assert e.line_span[0] <= e.line_span[1] <= len(lines)

    p.post_parse_summary()  # must not raise either


@pytest.mark.parametrize("seed", range(10))
def test_no_event_exceeds_input_or_loses_lines(seed):
    rng = random.Random(1000 + seed)
    lines = _random_lines(rng, 150)
    numbered = list(enumerate(lines, 1))
    events = list(InnovusParser().parse(numbered))
    for e in events:
        assert 1 <= e.line_no <= len(lines)
        # raw_text spans exactly line_span many physical lines.
        assert e.raw_text.count("\n") == e.line_span[1] - e.line_span[0]
