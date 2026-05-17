"""GenericParser unit + integration — §6, §11."""

import os
from datetime import datetime

from logbuster.parsers import GenericParser
from logbuster.schema import Severity, validate_event


def run(lines):
    numbered = list(enumerate(lines, 1))
    p = GenericParser()
    return p, list(p.parse(numbered))


def test_severity_keyword_scan():
    _, evs = run([
        "ERROR something failed",
        "WARNING low disk",
        "INFO progress",
        "DEBUG verbose detail",
        "Note: advisory text",
        "a line with no level at all",
    ])
    assert [e.severity for e in evs] == [
        Severity.ERROR, Severity.WARN, Severity.INFO, Severity.DEBUG,
        Severity.NOTE, Severity.UNKNOWN,
    ]


def test_confidence_05_when_severity_detected_else_03():
    _, evs = run(["ERROR boom", "plain text line"])
    assert evs[0].parser_confidence == 0.5
    assert evs[1].parser_confidence == 0.3


def test_generic_message_id_pattern():
    _, evs = run(["ERROR (DB-204): connection timed out"])
    assert evs[0].message_id == "DB-204"
    assert "DB-204" not in evs[0].body


def test_timestamp_parsed_for_common_formats():
    _, evs = run([
        "2024-03-11 09:15:02 INFO started",
        "2024-03-11T09:15:02 INFO iso-t",
        "no timestamp here",
    ])
    assert evs[0].timestamp == datetime(2024, 3, 11, 9, 15, 2)
    assert evs[1].timestamp == datetime(2024, 3, 11, 9, 15, 2)
    assert evs[2].timestamp is None


def test_generic_has_no_flow_knowledge():
    p, evs = run(["ERROR (X-1): place_design failed"])
    assert evs[0].stage is None
    assert evs[0].command_context is None
    assert evs[0].tool == "generic"
    assert evs[0].tool_version is None
    assert p.expected_completion_markers() == []  # §6.2
    assert p.detect(["anything", "at", "all"]) == 0.0


def test_trivial_whitespace_continuation_only():
    _, evs = run([
        "ERROR (DB-204): timed out",
        "    retrying in 5s",
        "INFO recovered",
    ])
    assert evs[0].line_span == (1, 2)
    assert evs[1].line_no == 3


def test_fixture_invariants_and_monotonic(fixtures_dir):
    path = os.path.join(fixtures_dir, "generic", "misc.log")
    with open(path) as f:
        lines = [ln.rstrip("\n") for ln in f]
    _, evs = run(lines)
    for e in evs:
        validate_event(e)
    nums = [e.line_no for e in evs]
    assert nums == sorted(nums)
