"""The Retrieval layer I/O contract — §3, §4, §8, §10 of retrieval_design.md.

Owned here exactly the way ``analysis/schema.py`` owns ``Finding`` and
``enrichment/schema.py`` owns ``Enrichment``: frozen v0.1 dataclasses plus
``validate_*`` tripwires. ``StructuredIntent`` is given verbatim by §4;
``Candidate`` is the §5 unit the three signals rank and §7 fuses;
``RetrievedContext`` is the product the Interaction layer consumes and the
§10 conversational-memory shape (``ConversationTurn``) it stores per turn.

The enum/field vocabularies are frozen at v0.1 — a change here is a schema
change, not a config tweak (the same stance ``SemanticCategory`` /
``FindingKind`` take). When the Agent & Memory doc lands it may supersede the
conversational-memory shape; until then this is the contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# Bumped only on a breaking change to the shapes below — downstream
# (Interaction, the agent loop) consumes these frozen objects only.
RETRIEVAL_SCHEMA_VERSION = "v0.1"

# §9 / §8.2: the explicit gap note never exceeds this (it is one of the
# never-dropped sections; assembly trims its tail, never omits it).
GAP_NOTE_MAX = 600


class SchemaError(ValueError):
    """Raised by the ``validate_*`` tripwires — the same role
    ``validate_event`` / ``validate_finding`` play upstream. A malformed
    record must never propagate to the answer-generation layer."""


# --- §4 intent ------------------------------------------------------------

@dataclass
class StructuredIntent:
    """§4 — the question translated into a bounded, structured target.

    ``llm_assisted`` records whether the single optional §4.2 call fired (it
    is the §12 ``intent_parsed`` audit payload's discriminator), never an
    input to retrieval scoring.
    """

    keywords: list[str] = field(default_factory=list)
    stage: str | None = None
    severity_floor: str | None = None        # a Severity value (ERROR/WARN/…)
    message_id: str | None = None
    time_hint: str | None = None             # "start"|"end"|"before"|"after"
    focus: str = ""                          # one-line normalized restatement
    is_followup: bool = False
    unanswerable_from_log: bool = False
    llm_assisted: bool = False               # §12 audit discriminator


# --- §5 candidate ---------------------------------------------------------

@dataclass
class Candidate:
    """One ranked item — a template (the §5 primary unit) or a specific
    event (when a question is line/instance-specific, §5/§15.1).

    ``per_signal_rank`` is filled by each signal (1-indexed); ``fused_score``
    and ``signals`` are filled by §7 fusion. ``key`` is the cross-signal
    identity §7 de-dupes on (multi-signal agreement is merged, not double
    counted).
    """

    kind: str                                 # "template" | "event"
    template_id: int | None = None
    event_line: int | None = None             # the line_no id convention
    text: str = ""                            # rendered descriptor (vec/display)
    severity: str = "UNKNOWN"
    count: int = 1                            # template event_count, else 1
    message_id: str | None = None
    stage: str | None = None
    description: str | None = None            # enrichment description, if any

    # Filled by signals / fusion.
    per_signal_rank: dict[str, int] = field(default_factory=dict)
    signals: list[str] = field(default_factory=list)
    fused_score: float = 0.0

    @property
    def key(self) -> tuple[str, int]:
        """Stable cross-signal identity for §7 de-dup. A template and an
        event are distinct namespaces (a template-id and a line-no may
        collide numerically)."""
        if self.kind == "template":
            return ("template", int(self.template_id))
        return ("event", int(self.event_line))


# --- §10 conversational memory --------------------------------------------

@dataclass
class RetrievedIds:
    """Every id that made it into the assembled context (§8.3 step 6). This
    is exactly what §10 stores per turn so a follow-up resolves
    deterministically against the prior turn's *actual* items."""

    event_lines: list[int] = field(default_factory=list)
    template_ids: list[int] = field(default_factory=list)
    kb_refs: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.event_lines or self.template_ids or self.kb_refs)


@dataclass
class ConversationTurn:
    """The Agent §2.5 shape, made concrete (§10): ``(role, content, ts,
    retrieved_ids)``. The Interaction layer owns the history list; retrieval
    only reads the prior turn's ``retrieved_ids`` for follow-up seeding."""

    role: str                                 # "user" | "assistant"
    content: str
    ts: datetime
    retrieved_ids: RetrievedIds = field(default_factory=RetrievedIds)


# --- the product ----------------------------------------------------------

@dataclass
class RetrievedContext:
    """What §6 of the pipeline emits → chat answer-generation (Interaction).

    ``provisional_kb_present`` is the locked-decision flag propagated to
    chat (§8.1): provisional KB content may inform the answer but must
    contribute **zero** to any expressed confidence. ``empty`` marks the §9
    honest-emptiness path. ``retrieved_ids`` is the §10 follow-up handle.
    """

    text: str
    intent: StructuredIntent
    retrieved_ids: RetrievedIds = field(default_factory=RetrievedIds)
    empty: bool = False                       # §9 honest-emptiness taken
    provisional_kb_present: bool = False      # §8.1 locked zero-confidence
    sections_dropped: list[str] = field(default_factory=list)  # §12 audit
    token_estimate: int = 0
    gap_note: str | None = None               # the §9 note, if any


# --- validation tripwires -------------------------------------------------

def validate_intent(i: StructuredIntent) -> None:
    """§4 invariants. ``keywords`` is a string list; ``severity_floor`` /
    ``time_hint`` are from their closed sets when set; an unanswerable intent
    is allowed to carry nothing else (it short-circuits, §4.3)."""
    if not isinstance(i.keywords, list) or not all(
            isinstance(k, str) for k in i.keywords):
        raise SchemaError(f"intent.keywords must be list[str], got "
                          f"{i.keywords!r}")
    if i.severity_floor is not None and i.severity_floor not in (
            "FATAL", "ERROR", "WARN", "INFO", "NOTE", "DEBUG"):
        raise SchemaError(
            f"intent.severity_floor not a Severity value: "
            f"{i.severity_floor!r}")
    if i.time_hint is not None and i.time_hint not in (
            "start", "end", "before", "after", "first", "last"):
        raise SchemaError(f"intent.time_hint unknown: {i.time_hint!r}")
    if not isinstance(i.is_followup, bool):
        raise SchemaError("intent.is_followup must be bool")
    if not isinstance(i.unanswerable_from_log, bool):
        raise SchemaError("intent.unanswerable_from_log must be bool")


def validate_retrieved_context(c: RetrievedContext, budget_tokens: int
                               ) -> None:
    """The §8 hard guarantee, restated as an invariant: the emitted context
    *provably* fits the chat working-memory budget (acceptance §16). Tests
    use this as the budget tripwire."""
    if not isinstance(c.intent, StructuredIntent):
        raise SchemaError(f"context.intent must be StructuredIntent, got "
                          f"{c.intent!r}")
    if not c.text.strip():
        raise SchemaError("retrieved context text is empty — §9 requires an "
                          "explicit honest note instead of nothing")
    if c.token_estimate > budget_tokens:
        raise SchemaError(
            f"context {c.token_estimate} tok exceeds budget {budget_tokens} "
            f"— §8.2 truncation must guarantee fit before this object exists")
    if c.gap_note is not None and len(c.gap_note) > GAP_NOTE_MAX:
        raise SchemaError(
            f"gap_note exceeds {GAP_NOTE_MAX} chars ({len(c.gap_note)})")
