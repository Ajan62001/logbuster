"""Retrieval configuration — §11 of retrieval_design.md.

Same convention as every other layer's ``config.py``: v1 keeps configuration
in code with the documented defaults (the design's TOML is the *shape*; a
stdlib TOML loader is deferred — 3.10 has no ``tomllib``). ``RetrievalConfig``
is the single source of truth and is constructed/overridden programmatically.

The ``LLMConfig`` here is deliberately attribute-compatible with the
enrichment/analysis ones (``base_url``/``model_name``/``temperature``/
``max_tokens_per_call``/``timeout_seconds``) so the *one optional intent call*
(§4.2) reuses the enrichment ``OllamaClient`` transport unchanged. Per-layer
model selection (audit A1, §11): the intent call may use a *smaller,
different* model than analysis — only the values differ here.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class LLMConfig:
    # §11 (+ audit A1 per-layer model): the optional intent-parse model.
    # Smaller/cheaper than analysis by intent — it only translates.
    model_name: str = "qwen2.5:7b-instruct"
    temperature: float = 0.0              # §4.2: pure translation, no creativity
    timeout_seconds: int = 20             # §4.2: tiny call, short budget
    max_tokens_per_call: int = 400        # §4.2 intent_llm_token_budget
    base_url: str = "http://localhost:11434"


@dataclass
class IntentConfig:
    # §11 [retrieval.intent]
    llm_disambiguation: bool = True       # allow the one optional intent call
    ambiguity_keyword_threshold: int = 6  # ≥ residual keywords ⇒ ambiguous
    intent_llm_token_budget: int = 400
    llm: LLMConfig = field(default_factory=LLMConfig)


@dataclass
class FusionConfig:
    # §11 [retrieval.fusion] — the §7 weighted-RRF knobs.
    rrf_k: int = 60                       # standard RRF constant (§7)
    w_structured: float = 1.0             # most precise when it fires
    w_keyword: float = 0.8
    w_vector: float = 0.7                 # most permissive ⇒ trails
    followup_pseudo_weight: float = 0.5   # §10 "was relevant last turn"


@dataclass
class VectorConfig:
    # §11 [retrieval.vector] — the §6 sidecar.
    enabled: bool = True
    sidecar_suffix: str = ".vec"
    embedding_model: str = "all-MiniLM-L6-v2"
    # Pure-stdlib reference embedder dimensionality (see vector.py). A real
    # MiniLM-class embedder is an injectable drop-in; this only sizes the
    # dependency-free fallback so the vector signal runs with no model.
    fallback_dim: int = 256


@dataclass
class BudgetConfig:
    # §11 [retrieval.budget] + §8.2 table. The fixed/never-dropped sections
    # (system, question, gap-note, output reservation) are not config — they
    # are contract, kept in assembly.py.
    history_tokens: int = 800
    kb_tokens: int = 700
    candidates_tokens: int = 2200
    # §8.2 fixed lines (kept here so a smaller model shrinks coherently, the
    # same stance analysis.ContextConfig takes).
    system_tokens: int = 500
    question_tokens: int = 150
    gap_note_tokens: int = 150
    output_reservation_tokens: int = 800


@dataclass
class RetrievalConfig:
    # §11 [retrieval]
    enabled: bool = True                  # master switch
    relevance_floor: float = 0.02         # §11: min fused score to include
    top_candidates_max: int = 25          # §11: hard cap pre-budget
    representative_events_for_top_n: int = 3  # §8.3: raw lines for top N

    # §8.2: the chat working-memory budget (Agent §2.1; ~5000 for the
    # 7B-class default). Smaller models reduce this and §8.2 shrinks the
    # candidates section first (assembly.py), the same discipline analysis
    # uses for surrounding-events.
    working_memory_budget_tokens: int = 5000

    intent: IntentConfig = field(default_factory=IntentConfig)
    fusion: FusionConfig = field(default_factory=FusionConfig)
    vector: VectorConfig = field(default_factory=VectorConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)

    def __post_init__(self) -> None:
        if self.relevance_floor < 0:
            raise ValueError(
                f"relevance_floor must be >= 0, got {self.relevance_floor}")
        if self.top_candidates_max < 1:
            raise ValueError(
                f"top_candidates_max must be >= 1, got "
                f"{self.top_candidates_max}")
