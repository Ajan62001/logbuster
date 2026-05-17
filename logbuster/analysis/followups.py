"""Follow-up generation — §9 of analysis_design.md.

A pure function: ``(finding, originating target, memory, kb, cfg, already-
investigated) → list[Target]``. The four §9.1 spawn rules, in priority order
(1→4) so that when more than ``max_per_finding`` fire, the most informative
survive the §9.2 cap.

Two hard structural bounds, both here:
* §9.3 no recursion — a finding that *is itself* a follow-up spawns nothing.
  This caps the investigation tree at depth 2.
* §9.2 cap — at most ``max_per_finding`` (2) targets returned.

The §9.2 *confidence ceiling* is NOT applied here (a Target carries no
confidence); the layer clamps the child finding via
``confidence.clamp_to_ceiling`` using the parent it records. De-duplication
against the agent queue is also the agent loop's job (§9.2), not this layer's
— we only avoid obvious self-duplicates (a follow-up onto our own line).
"""

from __future__ import annotations

import re

from .config import AnalysisConfig
from .memory import EpisodicMemory, KnowledgeBase
from .schema import Confidence, Finding, FindingKind, Target

# EDA message ids: ENCSP-1100, IMPSYN-1234, TECHLIB-12 … (parser-shaped).
_MSGID = re.compile(r"\b[A-Z][A-Z0-9]{1,15}-\d{1,6}\b")


def generate_followups(finding: Finding, origin: Target,
                        mem: EpisodicMemory, kb: KnowledgeBase,
                        cfg: AnalysisConfig,
                        investigated_msg_ids: set[str]) -> list[Target]:
    """Apply §9.1 rules under the §9.2/§9.3 bounds."""
    # §9.3: depth-2 cap — a follow-up's finding never spawns more.
    if origin.triggered_by_finding_id is not None:
        return []

    out: list[Target] = []
    fid = finding.finding_id

    # Rule 1 — a *different* message id named in the hypothesis, present in
    # the log, not already investigated.
    present = mem.message_ids_present()
    own = set(finding.kb_references)
    for mid in _MSGID.findall(finding.hypothesis):
        if (mid in present and mid not in investigated_msg_ids
                and mid not in own):
            out.append(Target(kind=FindingKind.GENERIC_ISSUE,
                               message_id=mid,
                               triggered_by_finding_id=fid))
            break  # one msg-id follow-up is enough; the cap is small

    # Rule 2 — MISSING_COMPLETION: chase the last error before the silence.
    if origin.kind is FindingKind.MISSING_COMPLETION:
        last_err = next(
            (e for e in reversed(mem.last_events(200))
             if e.severity.value in ("ERROR", "FATAL")), None)
        if last_err is not None:
            out.append(Target(kind=FindingKind.GENERIC_ISSUE,
                               primary_event_id=last_err.line_no,
                               line_no=last_err.line_no,
                               triggered_by_finding_id=fid))

    # Rule 3 — ERROR_CASCADE: a trigger event at a *different* line.
    if origin.kind is FindingKind.ERROR_CASCADE:
        primary_line = origin.line_no
        trigger = next(
            (ln for ln in sorted(finding.evidence_event_lines)
             if ln != primary_line), None)
        if trigger is not None:
            out.append(Target(kind=FindingKind.GENERIC_ISSUE,
                               primary_event_id=trigger, line_no=trigger,
                               triggered_by_finding_id=fid))

    # Rule 4 — LOW confidence + the KB doesn't cover the message id: look at
    # a similar template (a related one we already surfaced) for a clue.
    if finding.confidence is Confidence.LOW:
        rel_mids = [m for m in _MSGID.findall(finding.hypothesis)]
        uncovered = (not rel_mids) or any(
            m not in kb.known_message_ids() for m in rel_mids)
        sibling = next((tid for tid in finding.related_template_ids), None)
        if uncovered and sibling is not None:
            out.append(Target(kind=FindingKind.GENERIC_ISSUE,
                               primary_template_id=sibling,
                               triggered_by_finding_id=fid))

    # Drop obvious self-duplicates (a follow-up onto our own focal line).
    deduped: list[Target] = []
    for t in out:
        if t.line_no is not None and t.line_no == origin.line_no:
            continue
        deduped.append(t)

    return deduped[:cfg.followups.max_per_finding]
