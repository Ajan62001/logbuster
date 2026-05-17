"""The Event contract — §2 of parser_design.md.

Every parser produces this exact schema. Downstream code never knows which
parser produced an event. Breaking changes bump ``SCHEMA_VERSION``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

# v0.1 is the initial version (§2 "Schema versioning"). SQLite storage tags
# rows with this so a later schema change is detectable.
SCHEMA_VERSION = "v0.1"


class Severity(Enum):
    FATAL = "FATAL"      # tool died, unrecoverable
    ERROR = "ERROR"      # operation failed, may continue
    WARN = "WARN"        # potential issue, operation continues
    INFO = "INFO"        # progress / status
    NOTE = "NOTE"        # advisory note (Synopsys "Note:")
    DEBUG = "DEBUG"      # verbose/debug output
    UNKNOWN = "UNKNOWN"  # severity not determinable


@dataclass
class Event:
    # --- Location ---
    line_no: int                       # 1-indexed line in the original file
    line_span: tuple[int, int]         # (start, end); equal for single-line

    # --- Raw ---
    raw_text: str                      # original text, possibly multi-line

    # --- Provenance ---
    tool: str                          # "innovus" | "generic" | future tools
    tool_version: str | None           # extracted from banner if available
    parser_name: str                   # "InnovusParser" | "GenericParser"
    parser_confidence: float           # 0.0-1.0 confidence in this event

    # --- Time ---
    timestamp: datetime | None         # only if extractable from the line

    # --- Severity & ID ---
    severity: Severity                 # normalized
    severity_raw: str | None           # original token, e.g. "**ERROR"
    message_id: str | None             # e.g. "ENCSP-1100" — None if absent

    # --- Context ---
    stage: str | None                  # current flow stage; None if outside
    command_context: str | None        # last known active command/proc

    # --- Content ---
    body: str                          # message, severity/ID stripped, trimmed

    # --- Enrichment (filled in later, not by parser) ---
    template_id: int | None = None
    template_str: str | None = None
    tags: set[str] = field(default_factory=set)


class SchemaError(ValueError):
    """Raised by :func:`validate_event` when an invariant is violated."""


def validate_event(ev: Event) -> None:
    """Assert the §2 "Schema invariants". Used by tests and as a tripwire.

    Production code does not call this on the hot path; it is a contract
    check, not a parser responsibility.
    """
    if ev.line_no != ev.line_span[0]:
        raise SchemaError(
            f"line_no ({ev.line_no}) != line_span[0] ({ev.line_span[0]})"
        )
    if ev.line_span[1] < ev.line_span[0]:
        raise SchemaError(
            f"line_span end ({ev.line_span[1]}) < start ({ev.line_span[0]})"
        )
    if not isinstance(ev.severity, Severity):
        raise SchemaError(f"severity must be a Severity, got {ev.severity!r}")
    if not ev.tool:
        raise SchemaError("tool must be set and non-empty")
    if not 0.0 <= ev.parser_confidence <= 1.0:
        raise SchemaError(
            f"parser_confidence out of range: {ev.parser_confidence}"
        )
    # body must not carry the severity prefix or the (MSGID) parentheses.
    if ev.severity_raw and ev.body.lstrip().startswith(ev.severity_raw):
        raise SchemaError(f"body still carries severity prefix: {ev.body!r}")
