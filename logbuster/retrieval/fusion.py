"""Step 4 — fusion — §7 + §10 of retrieval_design.md.

Three ranked lists → one, via **weighted Reciprocal Rank Fusion**:

    score(item) = Σ_signal  w_signal / (k + rank_signal(item))

RRF is chosen over score normalization because the three signals' raw
scores are not commensurable (a match-density, a cosine, a severity rank);
RRF needs only *ranks*, sidestepping normalization entirely (§7). Multi-
signal agreement is rewarded naturally — an item surfaced by several signals
accumulates several terms. De-dup is by ``Candidate.key`` (a template and an
event are distinct namespaces).

§10 follow-up resolution is the fourth, *pseudo* signal: items that were
relevant last turn get an extra ``followup_pseudo_weight`` RRF term ranked
by their prior-turn position — so "tell me more about that" deterministically
biases toward the prior turn's actual items, no LLM guessing what "that"
meant.
"""

from __future__ import annotations

from .config import RetrievalConfig
from .schema import Candidate


def fuse(signals: dict[str, list[Candidate]], cfg: RetrievalConfig,
         followup_ranked: list[tuple[str, int]] | None = None
         ) -> list[Candidate]:
    """Merge the per-signal ranked lists into one fused, de-duplicated,
    descending-score list. ``followup_ranked`` is the prior turn's ordered
    candidate keys (§10); their pseudo-signal contribution is added here."""
    k = cfg.fusion.rrf_k
    w = {"structured": cfg.fusion.w_structured,
         "keyword": cfg.fusion.w_keyword,
         "vector": cfg.fusion.w_vector}

    merged: dict[tuple, Candidate] = {}

    def _slot(c: Candidate) -> Candidate:
        ex = merged.get(c.key)
        if ex is None:
            merged[c.key] = c
            return c
        # Multi-signal agreement: union the provenance onto the kept object.
        for s in c.signals:
            if s not in ex.signals:
                ex.signals.append(s)
        ex.per_signal_rank.update(c.per_signal_rank)
        return ex

    for name, cands in signals.items():
        for c in cands:
            slot = _slot(c)
            rank = slot.per_signal_rank.get(name)
            if rank is not None:
                slot.fused_score += w.get(name, 0.0) / (k + rank)

    # §10 pseudo-signal: "was relevant last turn", ranked by prior position.
    for key, prior_rank in (followup_ranked or []):
        c = merged.get(key)
        if c is not None:
            c.fused_score += cfg.fusion.followup_pseudo_weight / (
                k + prior_rank)
            if "followup" not in c.signals:
                c.signals.append("followup")
            c.per_signal_rank["followup"] = prior_rank

    out = list(merged.values())
    # Deterministic: score desc, then by key so ties never reorder per run.
    out.sort(key=lambda c: (-c.fused_score, c.key))
    return out
