"""The Analysis layer I/O contract — §3, §5.1, §8.1, §10.2 of analysis_design.md.

``Target`` (input) is given verbatim by §3.1. ``Finding`` (output) is *used*
all over the design (§3.2, §5.1, §8, §9, §10) but its field list is, per the
doc header, "defined in the Agent & Memory doc" — which does not exist yet.

Rather than block the whole layer on a doc that isn't written, this module
owns ``Finding`` as the Analysis layer's product, exactly the way
``enrichment/schema.py`` owns ``Enrichment``: a frozen v0.1 dataclass with a
``validate_finding`` tripwire. The fields are not invented — every one is
pinned by §5.1 (the LLM output spec), §6 (computed confidence), §9
(followups) or §10.2 (what the report renders). When the Agent & Memory doc
lands, it supersedes this module; until then this is the contract downstream
code (storage, report, agent loop) consumes. The enum *vocabularies* are
frozen at v0.1 — adding a kind is a schema change, not a config tweak (the
same stance ``SemanticCategory`` takes).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

# Bumped only on a breaking change to Target/Finding shape; storage tags
# findings with this so a later schema change is detectable (cf. the
# parser's SCHEMA_VERSION / enrichment's frozen-enum stance, §14).
ANALYSIS_SCHEMA_VERSION = "v0.1"

# §8.1 hard caps. Over-length is truncated *silently* (not a failure) — the
# same rule enrichment uses for description (§10 of that doc).
TITLE_MAX = 80
SUMMARY_MAX = 500
ACTION_MAX = 200


class FindingKind(Enum):
    """What the agent loop asked us to investigate (§3.1 ``Target.kind``).

    §3.1 lists FATAL_EVENT, ERROR_CASCADE, FIRST_STAGE_WARNING and a "...".
    §9.1 names MISSING_COMPLETION explicitly. The set is frozen at v0.1; the
    catch-all ``GENERIC_ISSUE`` keeps an unanticipated seed kind from being a
    schema error rather than silently dropped.
    """

    FATAL_EVENT          = "fatal_event"
    ERROR_CASCADE        = "error_cascade"
    FIRST_STAGE_WARNING  = "first_stage_warning"
    MISSING_COMPLETION   = "missing_completion"   # §4.4 / §9.1.2
    REPEATED_ERROR       = "repeated_error"
    GENERIC_ISSUE        = "generic_issue"        # catch-all seed


class Confidence(Enum):
    """Computed, never claimed (§6, design principle 4). Ordered so the
    report and the §9.2 ceiling can compare/clamp."""

    HIGH    = "high"
    MEDIUM  = "medium"
    LOW     = "low"
    UNKNOWN = "unknown"

    @property
    def rank(self) -> int:
        return {"high": 3, "medium": 2, "low": 1, "unknown": 0}[self.value]


class FindingStatus(Enum):
    """A per-target outcome is a *state*, never a silent absence — the same
    discipline ``EnrichmentStatus`` enforces (§3 of enrichment_design).

    OK       → a validated ``Finding`` was produced and is stored.
    REJECTED → a quality gate (§8.3) tripped; not stored, target failed.
    FAILED   → LLM/transport/validation gave up after the §8.4 budget.
    """

    OK       = "ok"
    REJECTED = "rejected"
    FAILED   = "failed"


@dataclass
class Target:
    """One investigation target — §3.1, given verbatim by the design."""

    kind: FindingKind
    primary_event_id: int | None = None
    primary_template_id: int | None = None
    stage: str | None = None
    line_no: int | None = None
    message_id: str | None = None
    triggered_by_finding_id: str | None = None   # set for followups (§9)


@dataclass
class Alternative:
    """A secondary hypothesis (§5.1 ``alternatives``). The *primary*
    hypothesis is singular by design (principle 3); alternatives live here so
    they never dilute it."""

    hypothesis: str
    reason: str


@dataclass
class Finding:
    """The Analysis layer's product. One cause hypothesis per finding
    (principle 3). Every claim is evidence-referenced (principle 6): the
    ``related_*`` / ``evidence_event_lines`` / ``kb_references`` lists are the
    audit trail, validated in §8.2 before this object exists.
    """

    # --- Identity / provenance ---
    finding_id: str                       # "F-001"; unique, assigned by layer
    kind: FindingKind
    prompt_version: str                   # §5.3 — makes regressions detectable
    model_name: str
    created_at: datetime
    triggered_by_finding_id: str | None = None   # parent, for §9 followups

    # --- LLM content (validated/truncated per §8.1) ---
    title: str = ""                       # <= TITLE_MAX
    summary: str = ""                     # <= SUMMARY_MAX
    hypothesis: str = ""                  # one cause, >= min_hypothesis_chars
    suggested_actions: list[str] = field(default_factory=list)  # 1..N, user-side
    alternatives: list[Alternative] = field(default_factory=list)

    # --- Confidence (computed §6, not the raw self-rating) ---
    confidence: Confidence = Confidence.UNKNOWN
    self_confidence: str = "low"          # raw LLM claim, kept for audit

    # --- Evidence references (cross-ref validated §8.2) ---
    kb_references: list[str] = field(default_factory=list)
    evidence_event_lines: list[int] = field(default_factory=list)
    related_event_ids: list[int] = field(default_factory=list)      # §4.2 step 8
    related_template_ids: list[int] = field(default_factory=list)   # §4.2 step 8

    # --- Placement (for the report §10.2 ordering & headers) ---
    stage: str = "unknown"
    severity: str = "UNKNOWN"
    line_range: tuple[int, int] | None = None

    # --- Audit (§7.3) ---
    used_followup_retrieval: bool = False


class SchemaError(ValueError):
    """Raised by :func:`validate_finding` when a §8.1 invariant breaks —
    the same tripwire role ``validate_event`` / ``validate_enrichment`` play.
    """


def validate_finding(f: Finding) -> None:
    """Assert the §8.1 schema invariants on an *assembled* ``Finding``.

    The layer's §8 validator coerces/truncates raw LLM output before a
    ``Finding`` is built; this is the contract check that a malformed record
    can never propagate to storage/report. Tests use it as a tripwire.
    """
    if not isinstance(f.kind, FindingKind):
        raise SchemaError(f"kind must be FindingKind, got {f.kind!r}")
    if not isinstance(f.confidence, Confidence):
        raise SchemaError(
            f"confidence must be Confidence, got {f.confidence!r}")
    if not f.finding_id:
        raise SchemaError("finding_id must be set and non-empty")
    if not f.prompt_version:
        raise SchemaError("prompt_version must be set (§5.3)")
    if len(f.title) > TITLE_MAX:
        raise SchemaError(
            f"title exceeds {TITLE_MAX} chars ({len(f.title)}) — must be "
            f"truncated in §8.1, not seen here")
    if len(f.summary) > SUMMARY_MAX:
        raise SchemaError(
            f"summary exceeds {SUMMARY_MAX} chars ({len(f.summary)})")
    # §8.3 quality gate, restated as an invariant: an OK finding always has a
    # non-trivial hypothesis and at least one action. (The layer rejects
    # before constructing; this guards programmatic construction too.)
    if len(f.hypothesis.strip()) < 10:
        raise SchemaError(
            f"hypothesis too short ({len(f.hypothesis.strip())} chars) — "
            f"should have been rejected by the §8.3 quality gate")
    if not f.suggested_actions:
        raise SchemaError(
            "suggested_actions empty — should have been rejected (§8.3)")
    for a in f.suggested_actions:
        if not isinstance(a, str):
            raise SchemaError(f"suggested_action not a str: {a!r}")
        if len(a) > ACTION_MAX:
            raise SchemaError(
                f"suggested_action exceeds {ACTION_MAX} chars ({len(a)})")
    if f.self_confidence not in ("high", "medium", "low"):
        raise SchemaError(
            f"self_confidence must be high/medium/low, got "
            f"{f.self_confidence!r}")
    if not all(isinstance(n, int) and not isinstance(n, bool)
               for n in f.evidence_event_lines):
        raise SchemaError(
            f"evidence_event_lines must be ints, got "
            f"{f.evidence_event_lines!r}")
    for alt in f.alternatives:
        if not isinstance(alt, Alternative):
            raise SchemaError(
                f"alternatives must be Alternative, got {alt!r}")
    if f.line_range is not None:
        lo, hi = f.line_range
        if hi < lo:
            raise SchemaError(f"line_range end {hi} < start {lo}")
