"""Confidence computation — §6 of analysis_design.md.

"Confidence is computed, not just claimed." (design principle 4) The LLM's
self-rating is *one* signal; the final enum is a score over self-rating + KB
backing + evidence grounding + a known message id, mapped through
configurable thresholds (§6.1, §11). The point is asymmetric (§6.2): a small
model cannot self-promote to HIGH without real backing, and an under-claimed
LOW with strong backing is allowed to rise.
"""

from __future__ import annotations

from .config import ConfidenceConfig
from .schema import Confidence


def explain_confidence(llm_self: str, kb_match: bool, evidence_count: int,
                       msg_id_known: bool,
                       cfg: ConfidenceConfig | None = None,
                       *, primary_parser_conf_ok: bool | None = None
                       ) -> tuple[Confidence, dict]:
    """The §6.1 score→enum rule with a per-signal breakdown. Single source of
    truth for the *scoring* arithmetic — ``compute_confidence`` delegates
    here, and debug mode shows the dict so "why MEDIUM not HIGH?" is
    answerable without re-deriving it.

    ``primary_parser_conf_ok`` is the audit-C3 signal: ``True`` when *all*
    primary evidence was parsed with ``parser_confidence`` above
    ``cfg.parser_confidence_min`` (a clean tool-specific parse, not the
    generic fallback), ``False`` when it was below, and ``None`` when there
    is no resolvable primary event to read it from (template-only with no
    representative event, or a §4.4 missing-completion target). When ``None``
    the component is *omitted* from the breakdown entirely, so it neither
    helps nor hurts and the breakdown stays exactly the additive score.

    The §6.2 backing cap (audit R4) is **not** applied here — it gates the
    final enum, not the score, and lives in :func:`apply_backing_cap` so the
    score breakdown remains a faithful sum (``total == sum(parts)``).
    """
    cfg = cfg or ConfidenceConfig()
    b: dict[str, int] = {}

    # LLM self-rating (the only signal the model controls).
    b["self"] = 2 if llm_self == "high" else 1 if llm_self == "medium" else 0
    # KB backing — the strongest non-LLM signal (§6.2).
    b["kb"] = 2 if kb_match else 0
    # Evidence grounding.
    b["evidence"] = 2 if evidence_count >= 3 else 1 if evidence_count else 0
    # A message id the KB actually knows.
    b["msg_id"] = 1 if msg_id_known else 0
    # Parser confidence in the primary evidence (audit C3): a clean
    # tool-specific parse is worth +1; the generic-fallback parse is not, so
    # weakly-parsed findings are appropriately downweighted. Omitted when the
    # signal is unavailable (``None``) — never a silent 0 that looks like a
    # judgment.
    if primary_parser_conf_ok is not None:
        b["parser_conf"] = 1 if primary_parser_conf_ok else 0

    score = sum(b.values())
    b["total"] = score

    # Map to the enum via the configured thresholds (§11), highest first.
    if score >= cfg.high_threshold:
        return Confidence.HIGH, b
    if score >= cfg.medium_threshold:
        return Confidence.MEDIUM, b
    if score >= cfg.low_threshold:
        return Confidence.LOW, b
    return Confidence.UNKNOWN, b


def apply_backing_cap(conf: Confidence, kb_match: bool, msg_id_known: bool,
                      cfg: ConfidenceConfig | None = None) -> Confidence:
    """§6.2 backing cap (audit R4). A small model that confidently asserts a
    cause with several real-but-possibly-irrelevant evidence lines can score
    its way to MEDIUM with *zero* external corroboration. This rule says:
    confidence cannot exceed LOW unless at least one of ``kb_match`` /
    ``msg_id_known`` is true — i.e. something outside the model's own words
    agrees. Configurable (``cfg.require_backing_above_low``, default on) so a
    deployment with a sparse KB can opt out; off → no cap.

    Composed *after* :func:`explain_confidence` and *before* the §9.2
    :func:`clamp_to_ceiling`; each is one orthogonal, single-sourced rule."""
    cfg = cfg or ConfidenceConfig()
    if (cfg.require_backing_above_low
            and not (kb_match or msg_id_known)
            and conf.rank > Confidence.LOW.rank):
        return Confidence.LOW
    return conf


def compute_confidence(llm_self: str, kb_match: bool, evidence_count: int,
                       msg_id_known: bool,
                       cfg: ConfidenceConfig | None = None,
                       *, primary_parser_conf_ok: bool | None = None
                       ) -> Confidence:
    """The §6.1 rule with the §11 thresholds, then the §6.2 backing cap.

    ``llm_self`` is the validated raw self-rating ("high"/"medium"/"low";
    anything else already coerced to "low" upstream — here it simply scores
    0, which is the same outcome). ``evidence_count`` is the number of
    *validated* ``evidence_event_lines`` (phantom lines already stripped in
    §8.2, so this can't be inflated by hallucination).
    """
    cfg = cfg or ConfidenceConfig()
    conf = explain_confidence(
        llm_self, kb_match, evidence_count, msg_id_known, cfg,
        primary_parser_conf_ok=primary_parser_conf_ok)[0]
    return apply_backing_cap(conf, kb_match, msg_id_known, cfg)


def clamp_to_ceiling(conf: Confidence, ceiling: Confidence) -> Confidence:
    """§9.2: a follow-up inherits its parent's confidence as a ceiling — a
    LOW parent's follow-ups cap at MEDIUM, etc. Implemented as "one step
    above the parent, never higher than the computed value"."""
    cap = {Confidence.UNKNOWN: Confidence.LOW,
           Confidence.LOW: Confidence.MEDIUM,
           Confidence.MEDIUM: Confidence.HIGH,
           Confidence.HIGH: Confidence.HIGH}[ceiling]
    return conf if conf.rank <= cap.rank else cap
