"""InnovusParser unit + integration — §5, §11."""

import os

from logbuster.parsers import InnovusParser
from logbuster.schema import Severity, validate_event


def run(lines):
    numbered = list(enumerate(lines, 1))
    p = InnovusParser()
    return p, list(p.parse(numbered))


# --- §5.1 severity normalization ---

def test_severity_normalization_table():
    p, evs = run([
        "**FATAL: (X-1): a",
        "**ERROR: (X-2): b",
        "**WARN: (X-3): c",
        "**WARNING: (X-4): d",
        "**INFO: (X-5): e",
        "Warning: legacy form",
        "Error: legacy form",
        "Note: advisory",
    ])
    sev = [e.severity for e in evs]
    assert sev == [
        Severity.FATAL, Severity.ERROR, Severity.WARN, Severity.WARN,
        Severity.INFO, Severity.WARN, Severity.ERROR,
        Severity.INFO,  # §5.1: Innovus "Note:" → INFO
    ]


def test_unknown_severity_for_plain_line():
    _, evs = run(["just some text without a level"])
    assert evs[0].severity is Severity.UNKNOWN
    assert evs[0].severity_raw is None


# --- §5.2 message-id extraction ---

def test_message_id_extracted_and_stripped_from_body():
    _, evs = run(["**WARN: (ENCSP-1100): Net foo has no driver"])
    e = evs[0]
    assert e.message_id == "ENCSP-1100"
    assert e.severity_raw == "**WARN"
    assert e.body == "Net foo has no driver"
    assert "ENCSP-1100" not in e.body
    assert "**WARN" not in e.body


def test_message_id_absent_is_none():
    _, evs = run(["**INFO: plain informational message"])
    assert evs[0].message_id is None


# --- §5.3 stage detection ---

def test_stage_transitions_track_current_stage():
    _, evs = run([
        "innovus 1> init_design",
        "**INFO: loaded",
        "innovus 2> place_design",
        "**INFO: placing",
        "innovus 3> routeDesign",
        "**INFO: routing",
    ])
    by_line = {e.line_no: e.stage for e in evs}
    assert by_line[2] == "init"
    assert by_line[4] == "placement"
    assert by_line[6] == "routing"


# --- §5.4 multi-line grouping ---

def test_whitespace_continuation_grouped():
    _, evs = run([
        "**WARN: (E-1): net has no driver",
        "    continuing without a driver",
        "innovus 2> next_cmd",
    ])
    assert evs[0].line_span == (1, 2)
    assert "continuing without a driver" in evs[0].raw_text


def test_tcl_stack_trace_is_one_event_tagged_trace():
    _, evs = run([
        '**ERROR: (IMPSP-2034): placement failed',
        "    while executing",
        '"place_design"',
        "    invoked from within",
        '"run_flow place"',
        "innovus 9> exit",
    ])
    err = evs[0]
    assert err.severity is Severity.ERROR
    assert err.line_span == (1, 5)
    assert "trace" in err.tags
    # The prompt line after the trace is a separate event.
    assert evs[1].line_no == 6


def test_continuation_grouping_is_bounded():
    lines = ["**ERROR: (E-1): boom"] + ["    cont"] * 500
    _, evs = run(lines)
    # First event capped at MAX_CONTINUATION_LINES (200).
    assert evs[0].line_span[1] - evs[0].line_span[0] + 1 == 200


# --- §5.5 expected completion markers ---

def test_completion_detected_in_clean_run(fixtures_dir):
    path = os.path.join(fixtures_dir, "innovus", "basic.log")
    with open(path) as f:
        lines = [ln.rstrip("\n") for ln in f]
    p, _ = run(lines)
    s = p.post_parse_summary()
    assert s["completion_seen"] is True
    assert s["likely_crashed"] is False


def test_crash_detected_when_completion_missing(fixtures_dir):
    path = os.path.join(fixtures_dir, "innovus", "crashed.log")
    with open(path) as f:
        lines = [ln.rstrip("\n") for ln in f]
    p, evs = run(lines)
    s = p.post_parse_summary()
    assert s["completion_seen"] is False
    assert s["likely_crashed"] is True
    assert any(e.severity is Severity.FATAL for e in evs)


# --- §5.6 command context ---

def test_command_context_tracks_latest_prompt_command():
    _, evs = run([
        "innovus 1> place_design",
        "**INFO: placing cells",
        "innovus 2> routeDesign",
        "**INFO: routing nets",
    ])
    assert evs[1].command_context == "place_design"
    assert evs[3].command_context == "routeDesign"


# --- §5 confidence + invariants ---

def test_recognized_severity_is_full_confidence():
    _, evs = run(["**ERROR: (E-1): something broke"])
    assert evs[0].parser_confidence == 1.0


def test_all_events_satisfy_schema_invariants(fixtures_dir):
    path = os.path.join(fixtures_dir, "innovus", "basic.log")
    with open(path) as f:
        lines = [ln.rstrip("\n") for ln in f]
    _, evs = run(lines)
    for e in evs:
        validate_event(e)
        assert e.tool == "innovus"
    nums = [e.line_no for e in evs]
    assert nums == sorted(nums)  # monotonic


def test_version_extracted_from_banner(fixtures_dir):
    path = os.path.join(fixtures_dir, "innovus", "basic.log")
    with open(path) as f:
        lines = [ln.rstrip("\n") for ln in f]
    p, _ = run(lines)
    assert p.post_parse_summary()["version"] == "21.13-s100_1"


# --- real-world Innovus formats (refined from logs under innovus_log/) ---

from datetime import datetime  # noqa: E402

from logbuster.driver import iter_file_lines  # noqa: E402


def test_cmd_echo_drives_stage_and_command_context():
    # Real logs echo Tcl commands as "<CMD> ...", not "innovus N>".
    _, evs = run([
        "<CMD> init_design",
        "**INFO: (X-1): loaded",
        "<CMD> floorPlan -site core",
        "**INFO: (X-2): fp",
        "<CMD> placeDesign",
        "**INFO: (X-3): placed",
        "<CMD> optDesign -postRoute",
        "**INFO: (X-4): opt",
    ])
    by = {e.line_no: e for e in evs}
    assert by[2].stage == "init"
    assert by[2].command_context == "init_design"
    assert by[4].stage == "floorplan"
    assert by[6].stage == "placement"
    assert by[8].stage == "signoff"
    assert by[8].command_context == "optDesign"


def test_real_severity_id_tab_format():
    # "**WARN: (IMPLF-119):\tmessage" — id in parens, TAB before body.
    _, evs = run(["**WARN: (IMPLF-119):\tLAYER 'nwell' has been found."])
    e = evs[0]
    assert e.severity is Severity.WARN
    assert e.message_id == "IMPLF-119"
    assert e.body == "LAYER 'nwell' has been found."
    assert "IMPLF-119" not in e.body and "**WARN" not in e.body


def test_real_ending_marker_is_completion():
    p, _ = run([
        "<CMD> init_design",
        "**INFO: (X-1): work",
        '--- Ending "Innovus" (totcpu=0:00:23.1, real=0:05:01, mem=532M) ---',
    ])
    s = p.post_parse_summary()
    assert s["completion_seen"] is True
    assert s["likely_crashed"] is False


def test_substage_ending_is_not_completion():
    # Sub-stage 'Ending "..."' must NOT count as run completion.
    p, _ = run([
        "<CMD> init_design",
        'Ending "Constraint file reading stats" (total cpu=0:00:00.1, '
        "real=0:00:00.0, peak res=310.5M, current mem=749.2M)",
    ])
    assert p.post_parse_summary()["completion_seen"] is False


def test_wrapper_prefix_stripped_but_raw_preserved(fixtures_dir):
    # §13.3 wrapper layer: "[MM/DD HH:MM:SS  Ns] " prefix.
    path = os.path.join(fixtures_dir, "innovus", "real_wrapped.log")
    p = InnovusParser()
    evs = list(p.parse(iter_file_lines(path)))

    warn = next(e for e in evs if e.severity is Severity.WARN)
    assert warn.message_id == "GLOBAL-100"
    assert warn.body.startswith("Global 'timing_disable")
    assert "[04/26" not in warn.body          # prefix stripped from body
    assert warn.raw_text.startswith("[04/26 ")  # but kept in raw_text (§2)
    # Year comes from the "Date:" banner; wrapper supplies MM/DD HH:MM:SS.
    assert warn.timestamp == datetime(2017, 4, 26, 2, 8, 7)

    s = p.post_parse_summary()
    assert s["version"] == "16.12-s051_1"
    assert s["completion_seen"] is True
    assert "init" in s["stages_seen"] and "placement" in s["stages_seen"]
    for e in evs:
        validate_event(e)


def test_plain_real_fixture_end_to_end(fixtures_dir):
    path = os.path.join(fixtures_dir, "innovus", "real_plain.log")
    p = InnovusParser()
    evs = list(p.parse(iter_file_lines(path)))
    sev = {s: 0 for s in Severity}
    for e in evs:
        validate_event(e)
        sev[e.severity] += 1
    assert sev[Severity.WARN] >= 2
    assert sev[Severity.ERROR] >= 1
    s = p.post_parse_summary()
    assert s["completion_seen"] is True
    assert set(s["stages_seen"]) >= {
        "init", "floorplan", "placement", "cts", "routing", "signoff"
    }
    assert any("table" in e.tags for e in evs)
