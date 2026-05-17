"""Multi-tool flow + driver end-to-end — §8, §14."""

import os

from logbuster.driver import FileParser, analyze_file
from logbuster.schema import Severity, validate_event


def test_parser_switches_generic_to_innovus(fixtures_dir):
    path = os.path.join(fixtures_dir, "multitool",
                        "generic_then_innovus.log")
    # Small detection window so the generic prologue is classified before
    # the Innovus banner appears (§8 mid-file re-detection).
    fp = FileParser(path, sample_size=3)
    evs = list(fp.events())

    for e in evs:
        validate_event(e)
    nums = [e.line_no for e in evs]
    assert nums == sorted(nums)

    tools = [s["tool"] for s in fp.sections]
    assert tools == ["generic", "innovus"]
    assert fp.summary()["multi_tool"] is True

    # Events carry the tool of the section that produced them (§8.4).
    gen = [e for e in evs if e.tool == "generic"]
    inv = [e for e in evs if e.tool == "innovus"]
    assert gen and inv
    assert max(e.line_no for e in gen) < min(e.line_no for e in inv)
    assert any(e.severity is Severity.ERROR and e.message_id == "IMPSP-2034"
               for e in inv)


def test_driver_end_to_end_no_crash_sensible_stream(fixtures_dir):
    path = os.path.join(fixtures_dir, "innovus", "basic.log")
    summary = analyze_file(path)
    assert summary["total_events"] > 10
    assert summary["tools"] == ["innovus"]
    assert summary["likely_crashed"] is False
    sec = summary["sections"][0]
    assert sec["summary"]["stages_missing"] == []


def test_crashed_run_flagged_end_to_end(fixtures_dir):
    path = os.path.join(fixtures_dir, "innovus", "crashed.log")
    summary = analyze_file(path)
    assert summary["likely_crashed"] is True


def test_empty_file_yields_no_events(tmp_path):
    p = tmp_path / "empty.log"
    p.write_text("")
    fp = FileParser(str(p))
    assert list(fp.events()) == []
    assert fp.summary()["total_events"] == 0


def test_encoding_errors_do_not_crash(tmp_path):
    p = tmp_path / "bad.log"
    p.write_bytes(b"**ERROR: (E-1): bad byte \xff here\ninnovus 1> exit\n")
    evs = list(FileParser(str(p)).events())
    assert len(evs) >= 1
    for e in evs:
        validate_event(e)
