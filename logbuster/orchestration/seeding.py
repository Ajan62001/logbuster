"""Causal-aware triage/seeding + the real ``priority_score``.

``analysis_design.md`` §1 is explicit: the Analysis layer "does **not** decide
what to investigate (that's the agent loop's seeding logic)". This module is
that logic. It replaces the honest stand-in ``pipeline._seed_targets`` /
``pipeline._standin_priority`` with a deterministic, no-LLM, no-DB seeder that
reasons about temporal precedence and cascades using only signals already
computed upstream (parser severity, clustering counts, enrichment).

Key correctness fix over the stand-in: the ``stages`` rollup is never
populated in v1 (the pipeline leaves it empty by decision), so the old
``stages_missing_completion()`` rollup read always returned nothing — a
crashed log produced *no* ``MISSING_COMPLETION`` seed. Tier B here falls back
to an events-tail heuristic, closing that latent gap.

No SQL lives here: the seeder reads the storage DAO's typed seed surface (and
the byte-identical ``InMemoryEpisodicMemory`` parity methods), so it stays
SQL-free per §2 principle 2 and is unit-testable with no database.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..analysis.memory import FileMeta
from ..analysis.schema import FindingKind, Target
from ..clustering.template import Template
from ..enrichment.schema import Enrichment
from ..schema import Event, Severity

# Tail window for the Tier-B crash heuristic, and the completion vocabulary
# that says "this run ended cleanly". Conservative defaults, not config: a
# false negative merely adds one MISSING_COMPLETION seed (ranked below FATAL,
# handled by the analysis §4.4 path) — never a wrong high-priority target.
_TAIL_WINDOW = 200
_COMPLETION_WORDS = ("completed", "finished", "exiting", "exited",
                     "normal exit", "done", "successfully", "terminated")


# --- target identity: the agent-loop global dedup key (§9.2) -------------

def target_identity(t: Target) -> tuple:
    """Deterministic, hashable dedup key for a ``Target``.

    Deliberately **excludes** ``triggered_by_finding_id``: two follow-ups
    onto the same evidence from different parents are the *same*
    investigation, and that is exactly the cascade case the agent loop must
    not re-investigate. Shared by the seeder's final pass and ``AgentLoop``
    so seeds and follow-ups dedupe against one identity notion.
    """
    kind = t.kind.value if isinstance(t.kind, FindingKind) else str(t.kind)
    return (kind, t.message_id, t.primary_template_id,
            t.primary_event_id, t.line_no, t.stage)


# --- the real priority score (single-sourced) ---------------------------

_KIND_WEIGHT = {
    FindingKind.FATAL_EVENT:        100,   # the tool died — top of any chain
    FindingKind.MISSING_COMPLETION:  90,   # the silence — terminal but urgent
    FindingKind.ERROR_CASCADE:       80,   # the trigger of a downstream storm
    FindingKind.FIRST_STAGE_WARNING: 70,   # the §4.2.4 smoking gun
    FindingKind.REPEATED_ERROR:      50,
    FindingKind.GENERIC_ISSUE:       30,   # the long tail
}
_SEV_WEIGHT = {"FATAL": 9, "ERROR": 6, "WARN": 3, "NOTE": 1,
               "INFO": 1, "DEBUG": 0, "UNKNOWN": 0}


def priority_score(*, kind: FindingKind, severity: str,
                   confidence_rank: int, line_no: int | None,
                   total_lines: int) -> float:
    """Deterministic. Drives both seed-queue ordering *and* the stored
    ``findings.priority_score`` (agent-doc R2) — single-sourced so "most
    important first" means one thing everywhere.

    Earlier-in-file ranks higher: an upstream trigger precedes the
    downstream cascade it caused. ``round(..., 4)`` keeps the stored REAL /
    ``--json`` bytes stable across platforms.
    """
    base = _KIND_WEIGHT.get(kind, 30)
    sev = _SEV_WEIGHT.get((severity or "UNKNOWN").upper(), 0)
    conf = max(0, min(3, confidence_rank))
    if line_no and total_lines and total_lines > 0:
        pos = 1.0 - (min(line_no, total_lines) / total_lines)   # 0..1
        temporal = round(pos * 10.0, 4)
    else:
        temporal = 0.0
    return float(base + sev + conf + temporal)


# --- the seed source protocol -------------------------------------------

@runtime_checkable
class SeedSource(Protocol):
    """Exactly the typed reads the seeder needs. ``EpisodicDAO`` and
    ``InMemoryEpisodicMemory`` both satisfy it structurally — no ABC change,
    no schema change, so the seeder is backing-agnostic and testable."""

    def all_templates(self) -> list[Template]: ...
    def top_error_templates(self, n: int) -> list[Template]: ...
    def get_enrichment(self, template_id: int) -> Enrichment | None: ...
    def first_severe_event_per_stage(self) -> list[Event]: ...
    def last_events(self, n: int) -> list[Event]: ...
    def stages_missing_completion(self) -> list: ...
    def file_meta(self) -> FileMeta: ...


def _looks_like_completion(ev: Event) -> bool:
    """A coarse, tool-agnostic "the run ended cleanly" predicate."""
    if ev.severity not in (Severity.INFO, Severity.NOTE):
        return False
    body = (ev.body or "").lower()
    return any(w in body for w in _COMPLETION_WORDS)


class Seeder:
    """Builds the priority-ordered, deduped, budget-capped seed list.

    Tiers (the order *is* the priority — truncation to
    ``budget.seed_targets_max`` therefore drops the generic tail first and
    keeps FATAL / missing-completion / first-severe-per-stage):

    * **A** FATAL templates — the tool dying, top of any causal order.
    * **B** MISSING_COMPLETION — rollup first (``[]`` in v1), then a tail
      crash heuristic (the latent-bug fix).
    * **C** first WARN/ERROR/FATAL per stage — the §4.2.4 smoking gun;
      ``is_root_cause_indicator`` ⇒ ERROR_CASCADE, a WARN ⇒
      FIRST_STAGE_WARNING, else ERROR_CASCADE. One per stage **collapses the
      cascade** (no per-duplicate downstream seeds).
    * **D** high-volume error templates ⇒ REPEATED_ERROR.
    * **E** remaining error templates ⇒ GENERIC_ISSUE (the old behaviour,
      now strictly the long tail).
    """

    def __init__(self, src: SeedSource, config, kb=None) -> None:
        self.src = src
        self.config = config
        self.kb = kb                            # reserved (unknown_message_ids)

    def seed(self) -> list[Target]:
        src = self.src
        cap = self.config.budget.seed_targets_max
        templates = src.all_templates()
        chosen: set[int] = set()                # template ids already seeded
        A: list[Target] = []
        B: list[Target] = []
        C: list[Target] = []
        D: list[Target] = []
        E: list[Target] = []

        # Tier A — FATAL.
        for t in templates:
            e = src.get_enrichment(t.template_id)
            is_fatal = ((e is not None and e.confirmed_severity == "FATAL")
                        or "FATAL" in t.severity_distribution)
            if is_fatal and t.template_id not in chosen:
                A.append(Target(kind=FindingKind.FATAL_EVENT,
                                 primary_template_id=t.template_id,
                                 line_no=t.first_line))
                chosen.add(t.template_id)

        # Tier B — MISSING_COMPLETION (rollup-first, tail-fallback).
        if src.stages_missing_completion():
            B.append(Target(kind=FindingKind.MISSING_COMPLETION))
        else:
            tail = src.last_events(_TAIL_WINDOW)
            last_severe = None
            saw_completion = False
            for ev in tail:
                if ev.severity in (Severity.ERROR, Severity.FATAL):
                    last_severe = ev
                if _looks_like_completion(ev):
                    saw_completion = True
            if last_severe is not None and not saw_completion:
                B.append(Target(kind=FindingKind.MISSING_COMPLETION))

        # Tier C — first severe (WARN+) per stage; cascade collapse.
        for ev in src.first_severe_event_per_stage():
            tid = ev.template_id
            if tid is not None and tid in chosen:
                continue
            en = src.get_enrichment(tid) if tid is not None else None
            if en is not None and en.is_root_cause_indicator:
                kind = FindingKind.ERROR_CASCADE
            elif ev.severity is Severity.WARN:
                kind = FindingKind.FIRST_STAGE_WARNING
            else:
                kind = FindingKind.ERROR_CASCADE   # earliest error == trigger
            C.append(Target(kind=kind, stage=ev.stage,
                             primary_event_id=ev.line_no, line_no=ev.line_no,
                             primary_template_id=tid))
            if tid is not None:
                chosen.add(tid)

        # Tiers D & E — one pass over the error templates (a single DAO
        # read): high-volume not already a trigger ⇒ REPEATED_ERROR (D),
        # everything else ⇒ GENERIC_ISSUE (E, the old stand-in behaviour,
        # now strictly the long tail). D precedes E in the A+B+C+D+E
        # assembly, so the priority order is identical to the two-loop form.
        for t in src.top_error_templates(cap):
            if t.template_id in chosen:
                continue
            if t.is_high_volume:
                D.append(Target(kind=FindingKind.REPEATED_ERROR,
                                 primary_template_id=t.template_id,
                                 line_no=t.first_line))
            else:
                E.append(Target(kind=FindingKind.GENERIC_ISSUE,
                                 primary_template_id=t.template_id))
            chosen.add(t.template_id)

        out: list[Target] = []
        seen: set[tuple] = set()
        for tgt in A + B + C + D + E:
            k = target_identity(tgt)
            if k in seen:
                continue
            seen.add(k)
            out.append(tgt)
        return out[:cap]
