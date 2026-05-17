"""Tool detection — §4, §7."""

from logbuster.parsers import InnovusParser
from logbuster.registry import GENERIC_PARSER, select_parser

INNOVUS_SAMPLE = [
    "#  Cadence Innovus(R) Implementation System.",
    "#  Version: v21.13-s100_1, built Mon Aug 14 10:22:01 2023",
    "innovus 1> init_design",
    "**INFO: (IMPSP-1100): Design loaded",
    "**WARN: (ENCSP-1100): net has no driver",
]

UNKNOWN_SAMPLE = [
    "2024-03-11 09:15:02 INFO starting job",
    "random application log line",
    "another unremarkable line",
]


def test_innovus_sample_scores_high():
    assert InnovusParser().detect(INNOVUS_SAMPLE) >= 0.7


def test_unknown_sample_scores_low_for_innovus():
    assert InnovusParser().detect(UNKNOWN_SAMPLE) < 0.3


def test_detect_never_raises_on_garbage():
    assert 0.0 <= InnovusParser().detect(["\x00\x01", "", "###"]) <= 1.0


def test_select_parser_routes_innovus():
    parser, score, low = select_parser(INNOVUS_SAMPLE)
    assert parser.tool == "innovus"
    assert score >= 0.7
    assert low is False


def test_select_parser_falls_back_to_generic():
    parser, score, low = select_parser(UNKNOWN_SAMPLE)
    assert parser is GENERIC_PARSER
    assert parser.tool == "generic"


def test_weak_signals_combine_above_low_threshold():
    # No banner, but a prompt + two **-severity lines should still clear 0.3.
    weak = [
        "innovus 4> place_design",
        "**WARN: (E-1): a",
        "**ERROR: (E-2): b",
    ]
    parser, score, low = select_parser(weak)
    assert parser.tool == "innovus"
    assert score >= 0.3
