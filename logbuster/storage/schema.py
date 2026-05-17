"""The Storage contract — §4, §5, §8, §12 of storage_design.md.

This module owns three things, exactly the way every other layer's
``schema.py`` owns its product type:

1. **The DDL** (§4 episodic, §5 semantic) — the single place raw ``CREATE
   TABLE`` text lives. The DAO classes execute it; nobody else sees it.
2. **The row dataclasses storage introduces** — ``Stage`` (§4.5, AUDIT G5),
   ``KBProposal`` (§4.7, AUDIT C2), ``KBMessageID`` / ``KBRunbook`` (§5),
   ``StoredFinding`` (§4.6).  ``Event`` / ``Template`` / ``Enrichment`` /
   ``Finding`` are owned upstream and reused verbatim — storage never
   redefines a frozen contract.
3. **The error hierarchy** (§12) — every storage failure mode is a distinct
   type so callers can tell "refuse, tell the user ``--force``" (G4) apart
   from "the disk is full, abort the run" (principle 6).

``StoredFinding`` deliberately is *not* ``analysis.Finding``: §4.6 persists a
projection (it adds ``priority_score``/``status``/``created_by`` and drops
``self_confidence``/``evidence_event_lines``, which the design folded into
``related_event_ids``/``line_range``). Reconstructing a full ``Finding`` on
read would fake fields that were never stored; the honest row type is the
contract — the same stance ``analysis/schema.py`` documents for ``Finding``.

``SCHEMA_VERSION`` is an **integer starting at 1** (§8) — distinct from the
parser's ``"v0.1"`` string. Storage owns DB-level versioning; migrations are
forward-only (see ``migrations.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# §8: integer, starts at 1, bumped per breaking schema change. The DB stores
# this in ``meta``; ``migrations.apply`` reconciles an older DB forward and
# refuses a newer one (never silently corrupts).
#
# v2 (orchestration_design.md §7.1): adds ``pending_targets`` — the minimal
# queue persistence that makes ``logagent continue`` a real v1 feature.
# Budget exhaustion is *expected* on large logs (the budgets are deliberately
# tight), so "14 items skipped, no way to resume" is a poor primary-path
# experience; §7.1 decided to add exactly this, minimally. ``migrations.py``
# was built as "the scaffold the first real 2 will register into" — this is
# that 2.
SCHEMA_VERSION = 2


# --- error hierarchy (§12) ------------------------------------------------

class StorageError(Exception):
    """Base for every storage failure. A failed DB *write* is fatal and
    bubbles up (principle 6) — unlike non-fatal LLM/parse degradation."""


class StorageCollisionError(StorageError):
    """G4: ``<logfile>.db`` exists but its ``logfile_sha256`` differs — a
    stale DB from a different log at this path. Refuse; instruct ``--force``.
    Not a crash: the message is actionable."""


class StorageVersionError(StorageError):
    """§8: the DB's ``schema_version`` is newer than this code's. Refuse to
    open rather than silently corrupt with an older binary."""


class StorageCorruptError(StorageError):
    """§12: the episodic DB is unreadable. Reports which table; the caller
    offers ``--force`` to recreate. Storage never auto-deletes user data."""


class SchemaError(ValueError):
    """Raised by the ``validate_*`` tripwires — the same role
    ``validate_event`` / ``validate_enrichment`` / ``validate_finding`` play
    upstream. A malformed row must never reach SQLite."""


# --- pipeline phases (§2 principle 7 / G1) --------------------------------

# Strict v1 order (§2.7). ``meta.last_phase_completed`` is one of these (or
# the sentinel ``NONE``); crash-resume skips everything <= it.
PHASES = ("parse", "cluster", "enrich", "analyze")
PHASE_NONE = "none"


def next_phase(last_completed: str) -> str | None:
    """The phase to resume at, or ``None`` when the pipeline is finished.
    ``last_completed == PHASE_NONE`` → start at ``parse`` (G1)."""
    if last_completed == PHASE_NONE:
        return PHASES[0]
    if last_completed not in PHASES:
        raise SchemaError(f"unknown phase {last_completed!r}")
    i = PHASES.index(last_completed)
    return PHASES[i + 1] if i + 1 < len(PHASES) else None


# --- audit event vocabulary (§4.8) ----------------------------------------

# The agent doc (§6, "the 11 types") is unwritten, so — like
# ``analysis/schema.py`` with ``Finding`` — storage names the types it can
# pin from the docs that *do* exist and stays permissive: ``audit()`` accepts
# any string (fail-loud is for DB writes, not vocabulary). When the agent doc
# lands it freezes this set.
KNOWN_AUDIT_EVENTS: frozenset[str] = frozenset({
    "phase_started", "phase_completed", "db_created", "db_resumed",
    "schema_migrated", "finding_cache_hit", "finding_cache_miss",
    "enrichment_cache_hit", "kb_proposal_added", "finding_stored",
    "collision_refused",
    # v2 / orchestration §7.1 — the continue queue lifecycle.
    "pending_targets_saved", "pending_targets_loaded",
    "pending_targets_cleared",
})


# --- §4.5 (AUDIT G5): the stage rollup ------------------------------------

@dataclass
class Stage:
    """One row of the ``stages`` table. Populated at clustering-finalize
    (events carry ``stage``; this is the rollup Analysis §4.2 reads).

    ``completed`` combines two signals (§4.5): the next stage starting and
    the parser's ``expected_completion_markers``. ``completed=False`` with
    ``end_line is None`` is a prime ``MISSING_COMPLETION`` seed.
    """

    stage_name: str
    sequence_index: int                       # order the stage appeared
    start_line: int | None = None
    end_line: int | None = None               # None → stage never ended
    completed: bool = False
    event_count: int = 0
    error_count: int = 0
    warn_count: int = 0
    first_warn_event_id: int | None = None    # the classic smoking gun
    first_error_event_id: int | None = None
    stage_id: int | None = None               # assigned by storage on write


# --- §4.7 (AUDIT C2): the LLM→KB review queue -----------------------------

@dataclass
class KBProposal:
    """A provisional KB entry the Analysis layer proposes. Lives in episodic
    memory (it is about *this run's* discoveries); reaches ``knowledge.db``
    only after a human runs ``kb review`` and approves (§4.7). This is the
    single sanctioned LLM→semantic path and it is gated."""

    tool: str
    proposed_meaning: str
    message_id: str | None = None
    proposed_causes: list[str] = field(default_factory=list)
    proposed_fix: str | None = None
    source_finding_id: str | None = None
    llm_model: str = ""
    created_at: datetime | None = None        # set by storage if None
    review_status: str = "pending"            # pending|approved|rejected
    proposal_id: int | None = None            # assigned by storage on write


# --- §4.6: the persisted finding projection -------------------------------

@dataclass
class StoredFinding:
    """The ``findings`` row as stored (§4.6). ``store_finding`` builds this
    from an ``analysis.Finding`` plus the agent-doc-only fields
    (``priority_score`` R2, ``created_by``, ``prompt_hash`` G2) that the
    frozen ``Finding`` dataclass does not carry."""

    finding_id: str
    kind: str
    title: str
    summary: str
    hypothesis: str
    confidence: str
    priority_score: float                     # AUDIT R2 / decision 4
    created_at: datetime
    created_by: str                           # rca_pipeline|chat|followup
    llm_model: str
    prompt_hash: str                          # AUDIT G2 finding-cache key
    prompt_version: str
    primary_event_id: int | None = None
    primary_template_id: int | None = None
    related_event_ids: list[int] = field(default_factory=list)
    related_template_ids: list[int] = field(default_factory=list)
    stage: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    suggested_actions: list[str] = field(default_factory=list)
    alternatives: list[dict] = field(default_factory=list)  # [{hypothesis,reason}]
    kb_references: list[str] = field(default_factory=list)
    triggered_by_finding_id: str | None = None
    status: str = "open"                      # open|dismissed|confirmed
    user_notes: str = ""


# --- §5: semantic-store row types -----------------------------------------

@dataclass
class KBMessageID:
    """One ``kb_message_ids`` row (§5). Compiled from version-controlled
    ``knowledge/message_ids/*.yaml``; the DB is a derived artifact."""

    message_id: str
    tool: str
    meaning: str
    severity_hint: str | None = None
    common_causes: list[str] = field(default_factory=list)
    typical_fix: str | None = None
    provisional: bool = False                 # 1 = approved-from-proposal
    source_file: str = ""
    updated_at: datetime | None = None


@dataclass
class KBRunbook:
    """One ``kb_runbooks`` row (§5). Compiled from
    ``knowledge/runbooks/*.md`` (optional ``---`` front-matter)."""

    runbook_id: str
    title: str
    body_md: str
    category: str | None = None               # maps to SemanticCategory
    stage: str | None = None
    source_file: str = ""
    updated_at: datetime | None = None


# --- validation tripwires -------------------------------------------------

def validate_stage(s: Stage) -> None:
    """§4.5 invariants. Counts are non-negative; an event-bearing stage has a
    start; ``error/warn`` cannot exceed ``event_count``."""
    if not s.stage_name:
        raise SchemaError("stage_name must be set and non-empty")
    if s.sequence_index < 0:
        raise SchemaError(f"sequence_index negative: {s.sequence_index}")
    for fld in ("event_count", "error_count", "warn_count"):
        if getattr(s, fld) < 0:
            raise SchemaError(f"{fld} negative: {getattr(s, fld)}")
    if s.error_count + s.warn_count > s.event_count:
        raise SchemaError(
            f"error+warn ({s.error_count}+{s.warn_count}) exceeds "
            f"event_count ({s.event_count}) for stage {s.stage_name!r}")
    if s.event_count and s.start_line is None:
        raise SchemaError(
            f"stage {s.stage_name!r} has events but no start_line")
    if (s.start_line is not None and s.end_line is not None
            and s.end_line < s.start_line):
        raise SchemaError(
            f"stage {s.stage_name!r} end_line {s.end_line} < "
            f"start_line {s.start_line}")


def validate_kb_proposal(p: KBProposal) -> None:
    """§4.7 invariants. A proposal must carry tool + a non-trivial meaning;
    ``review_status`` is one of the three states (a state, never absent)."""
    if not p.tool:
        raise SchemaError("kb proposal: tool must be set")
    if not p.proposed_meaning or not p.proposed_meaning.strip():
        raise SchemaError("kb proposal: proposed_meaning must be non-empty")
    if p.review_status not in ("pending", "approved", "rejected"):
        raise SchemaError(
            f"kb proposal: bad review_status {p.review_status!r}")
    if not isinstance(p.proposed_causes, list):
        raise SchemaError("kb proposal: proposed_causes must be a list")


def validate_stored_finding(f: StoredFinding) -> None:
    """§4.6 invariant, the one a SQLite ``CHECK`` cannot express cleanly:
    every finding is anchored to evidence — a primary event *or* a primary
    template. Enforced here at the DAO boundary, exactly as §4.6 specifies."""
    if not f.finding_id:
        raise SchemaError("finding_id must be set and non-empty")
    if f.primary_event_id is None and f.primary_template_id is None:
        raise SchemaError(
            f"finding {f.finding_id}: must anchor to a primary_event_id or "
            f"primary_template_id (§4.6 evidence invariant)")
    if f.status not in ("open", "dismissed", "confirmed"):
        raise SchemaError(
            f"finding {f.finding_id}: bad status {f.status!r}")
    if not isinstance(f.priority_score, (int, float)) or isinstance(
            f.priority_score, bool):
        raise SchemaError(
            f"finding {f.finding_id}: priority_score must be a number "
            f"(AUDIT R2), got {f.priority_score!r}")


# --- DDL (§4 episodic, §5 semantic) ---------------------------------------
#
# Verbatim from storage_design.md §4/§5. The DAO classes are the *only*
# code that executes this; the §15 "no raw SQL outside storage" grep test
# treats this module as the sanctioned home.

EPISODIC_DDL = """
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE events (
    event_id           INTEGER PRIMARY KEY,
    line_no            INTEGER NOT NULL,
    line_start         INTEGER NOT NULL,
    line_end           INTEGER NOT NULL,
    raw_text           TEXT,
    tool               TEXT NOT NULL,
    tool_version       TEXT,
    parser_name        TEXT NOT NULL,
    parser_confidence  REAL NOT NULL,
    timestamp          TEXT,
    severity           TEXT NOT NULL,
    severity_raw       TEXT,
    message_id         TEXT,
    stage              TEXT,
    command_context    TEXT,
    body               TEXT NOT NULL,
    template_id        INTEGER,
    template_str       TEXT,
    tags_json          TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE templates (
    template_id              INTEGER PRIMARY KEY,
    tool                     TEXT NOT NULL,
    template_str             TEXT NOT NULL,
    drain3_cluster_id        INTEGER NOT NULL,
    event_count              INTEGER NOT NULL,
    first_line               INTEGER NOT NULL,
    last_line                INTEGER NOT NULL,
    severity_distribution    TEXT NOT NULL,
    stage_distribution       TEXT NOT NULL,
    message_id_distribution  TEXT NOT NULL,
    first_seen               TEXT,
    last_seen                TEXT,
    time_span_seconds        REAL,
    is_error_template        INTEGER NOT NULL,
    is_warning_template      INTEGER NOT NULL,
    is_high_volume           INTEGER NOT NULL,
    spans_multiple_stages    INTEGER NOT NULL
);

CREATE TABLE enrichments (
    template_id            INTEGER PRIMARY KEY REFERENCES templates(template_id),
    status                 TEXT NOT NULL,
    confirmed_severity     TEXT,
    semantic_category      TEXT,
    description            TEXT,
    is_root_cause_indicator INTEGER,
    model_name             TEXT NOT NULL,
    prompt_version         TEXT NOT NULL,
    enriched_at            TEXT NOT NULL,
    cache_hit              INTEGER NOT NULL,
    failure_reason         TEXT
);

CREATE TABLE stages (
    stage_id            INTEGER PRIMARY KEY,
    stage_name          TEXT NOT NULL,
    sequence_index      INTEGER NOT NULL,
    start_line          INTEGER,
    end_line            INTEGER,
    completed           INTEGER NOT NULL,
    event_count         INTEGER NOT NULL,
    error_count         INTEGER NOT NULL,
    warn_count          INTEGER NOT NULL,
    first_warn_event_id INTEGER,
    first_error_event_id INTEGER
);

CREATE TABLE findings (
    finding_id            TEXT PRIMARY KEY,
    kind                  TEXT NOT NULL,
    title                 TEXT NOT NULL,
    summary               TEXT NOT NULL,
    primary_event_id      INTEGER REFERENCES events(event_id),
    primary_template_id   INTEGER REFERENCES templates(template_id),
    related_event_ids     TEXT NOT NULL DEFAULT '[]',
    related_template_ids  TEXT NOT NULL DEFAULT '[]',
    stage                 TEXT,
    line_start            INTEGER,
    line_end              INTEGER,
    hypothesis            TEXT NOT NULL,
    suggested_actions     TEXT NOT NULL,
    alternatives          TEXT NOT NULL DEFAULT '[]',
    kb_references         TEXT NOT NULL DEFAULT '[]',
    confidence            TEXT NOT NULL,
    priority_score        REAL NOT NULL,
    created_at            TEXT NOT NULL,
    created_by            TEXT NOT NULL,
    triggered_by_finding_id TEXT,
    llm_model             TEXT NOT NULL,
    prompt_hash           TEXT NOT NULL,
    prompt_version        TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'open',
    user_notes            TEXT NOT NULL DEFAULT ''
);

CREATE TABLE kb_proposals (
    proposal_id       INTEGER PRIMARY KEY,
    message_id        TEXT,
    tool              TEXT NOT NULL,
    proposed_meaning  TEXT NOT NULL,
    proposed_causes   TEXT NOT NULL DEFAULT '[]',
    proposed_fix      TEXT,
    source_finding_id TEXT REFERENCES findings(finding_id),
    llm_model         TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    review_status     TEXT NOT NULL DEFAULT 'pending'
);

CREATE TABLE audit_log (
    audit_id    INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    session_id  TEXT,
    event_type  TEXT NOT NULL,
    payload     TEXT NOT NULL
);

CREATE TABLE pending_targets (
    seq                     INTEGER PRIMARY KEY AUTOINCREMENT,
    kind                    TEXT NOT NULL,
    primary_event_id        INTEGER,
    primary_template_id     INTEGER,
    stage                   TEXT,
    line_no                 INTEGER,
    message_id              TEXT,
    triggered_by_finding_id TEXT,
    created_at              TEXT NOT NULL
);
"""

# §11: indexes are created *after* the bulk event insert, not before — index
# maintenance during 50M inserts is the classic SQLite slowdown. The DAO
# applies these at parser-phase end.
# ``IF NOT EXISTS`` so a §12 "resume parse from scratch" re-run that reaches
# parser-phase end again is idempotent (principle 4) rather than fatal.
EPISODIC_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_events_severity   ON events(severity);
CREATE INDEX IF NOT EXISTS idx_events_template   ON events(template_id);
CREATE INDEX IF NOT EXISTS idx_events_stage      ON events(stage);
CREATE INDEX IF NOT EXISTS idx_events_message_id ON events(message_id);
CREATE INDEX IF NOT EXISTS idx_events_line       ON events(line_no);
CREATE INDEX IF NOT EXISTS idx_templates_tool        ON templates(tool);
CREATE INDEX IF NOT EXISTS idx_templates_high_volume ON templates(is_high_volume);
CREATE INDEX IF NOT EXISTS idx_templates_error       ON templates(is_error_template);
CREATE INDEX IF NOT EXISTS idx_findings_confidence ON findings(confidence);
CREATE INDEX IF NOT EXISTS idx_findings_kind       ON findings(kind);
CREATE INDEX IF NOT EXISTS idx_findings_prompt_hash ON findings(prompt_hash);
CREATE INDEX IF NOT EXISTS idx_stages_name ON stages(stage_name);
CREATE INDEX IF NOT EXISTS idx_audit_session ON audit_log(session_id);
CREATE INDEX IF NOT EXISTS idx_audit_type    ON audit_log(event_type);
"""

SEMANTIC_DDL = """
CREATE TABLE kb_message_ids (
    message_id     TEXT PRIMARY KEY,
    tool           TEXT NOT NULL,
    severity_hint  TEXT,
    meaning        TEXT NOT NULL,
    common_causes  TEXT NOT NULL DEFAULT '[]',
    typical_fix    TEXT,
    provisional    INTEGER NOT NULL DEFAULT 0,
    source_file    TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE kb_runbooks (
    runbook_id   TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    category     TEXT,
    stage        TEXT,
    body_md      TEXT NOT NULL,
    source_file  TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX idx_runbooks_category ON kb_runbooks(category);
CREATE INDEX idx_runbooks_stage    ON kb_runbooks(stage);
"""
