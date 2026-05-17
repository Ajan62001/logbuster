"""Schema invariants — §2."""

import pytest

from logbuster.schema import (
    SCHEMA_VERSION,
    Event,
    SchemaError,
    Severity,
    validate_event,
)


def _ev(**kw):
    base = dict(
        line_no=1, line_span=(1, 1), raw_text="x", tool="generic",
        tool_version=None, parser_name="GenericParser",
        parser_confidence=0.5, timestamp=None, severity=Severity.INFO,
        severity_raw=None, message_id=None, stage=None,
        command_context=None, body="x",
    )
    base.update(kw)
    return Event(**base)


def test_schema_version_is_v01():
    assert SCHEMA_VERSION == "v0.1"


def test_severity_members():
    assert {s.value for s in Severity} == {
        "FATAL", "ERROR", "WARN", "INFO", "NOTE", "DEBUG", "UNKNOWN"
    }


def test_valid_event_passes():
    validate_event(_ev())


def test_line_no_must_equal_span_start():
    with pytest.raises(SchemaError):
        validate_event(_ev(line_no=2, line_span=(1, 1)))


def test_span_end_not_before_start():
    with pytest.raises(SchemaError):
        validate_event(_ev(line_span=(1, 0)))


def test_confidence_range_enforced():
    with pytest.raises(SchemaError):
        validate_event(_ev(parser_confidence=1.5))


def test_body_must_not_carry_severity_prefix():
    with pytest.raises(SchemaError):
        validate_event(_ev(severity_raw="**ERROR", body="**ERROR boom"))


def test_tool_must_be_set():
    with pytest.raises(SchemaError):
        validate_event(_ev(tool=""))
