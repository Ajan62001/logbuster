"""Step 3 — the three signals — §5 of retrieval_design.md.

Each signal independently returns a *ranked* list of candidates. They are
complementary by construction (§5.4): keyword=literal, vector=semantic,
structured=metadata — each strong exactly where the others are weak. §7
fusion exploits the complementarity; this module never fuses, it only ranks.

Every signal stamps ``per_signal_rank[name]`` (1-indexed) and appends its
name to ``signals`` so fusion can merge multi-signal agreement by
``Candidate.key`` (and reward it, which RRF does naturally).
"""

from __future__ import annotations

from .config import RetrievalConfig
from .memory import RetrievalMemory, _candidate_from_template
from .schema import Candidate, StructuredIntent
from .vector import Embedder, VectorIndex


def _rank(cands: list[Candidate], name: str) -> list[Candidate]:
    for i, c in enumerate(cands, 1):
        c.per_signal_rank[name] = i
        if name not in c.signals:
            c.signals.append(name)
    return cands


def keyword_signal(intent: StructuredIntent, mem: RetrievalMemory,
                   cfg: RetrievalConfig) -> list[Candidate]:
    """§5.1: lexical match over event bodies / template strings / enrichment
    descriptions, ranked by match density × event_count. Cheap, precise,
    literal — weak on paraphrase (which is why the vector signal exists)."""
    cands = mem.keyword_candidates(intent.keywords, cfg.top_candidates_max)
    return _rank(cands, "keyword")


def vector_signal(intent: StructuredIntent, mem: RetrievalMemory,
                  index: VectorIndex | None, embedder: Embedder | None,
                  cfg: RetrievalConfig) -> list[Candidate]:
    """§5.2: cosine similarity over template embeddings, ranked by
    similarity to the embedded ``intent.focus``. Handles paraphrase the
    keyword signal misses; weak on exact ids — the inverse of keyword.

    §6.4: a missing index or absent embedder yields nothing and fusion
    proceeds on the other two signals (degrade, never fail)."""
    if index is None or embedder is None or len(index) == 0:
        return []
    probe = intent.focus.strip() or " ".join(intent.keywords)
    if not probe:
        return []
    qv = embedder.embed([probe])[0]
    hits = index.query(qv, cfg.top_candidates_max)
    cands: list[Candidate] = []
    for tid, sim in hits:
        if sim <= 0.0:                       # no meaningful overlap
            continue
        t = mem.get_template(tid)
        if t is None:
            continue
        enr = mem.get_enrichment(tid)
        cands.append(_candidate_from_template(t, enr))
    return _rank(cands, "vector")


def structured_signal(intent: StructuredIntent, mem: RetrievalMemory,
                       cfg: RetrievalConfig) -> list[Candidate]:
    """§5.3: pure-metadata filter on stage / severity_floor / message_id /
    time_hint, ranked by severity then count. Highest-precision when the
    question is specific, empty when it is vague — complementary again."""
    cands = mem.structured_candidates(
        stage=intent.stage, severity_floor=intent.severity_floor,
        message_id=intent.message_id, time_hint=intent.time_hint,
        limit=cfg.top_candidates_max)
    return _rank(cands, "structured")


def run_signals(intent: StructuredIntent, mem: RetrievalMemory,
                index: VectorIndex | None, embedder: Embedder | None,
                cfg: RetrievalConfig) -> dict[str, list[Candidate]]:
    """Run all three (§3 step 3 — independent; order here is irrelevant,
    fusion only needs ranks). Returns ``{signal_name: ranked_candidates}``;
    the §12 ``retrieval_signals`` audit reads the per-signal counts."""
    return {
        "structured": structured_signal(intent, mem, cfg),
        "keyword": keyword_signal(intent, mem, cfg),
        "vector": vector_signal(intent, mem, index, embedder, cfg),
    }
