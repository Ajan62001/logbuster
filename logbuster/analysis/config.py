"""Analysis configuration — §11 of analysis_design.md.

Same convention as ``EnrichmentConfig``: v1 keeps configuration in code with
the documented defaults (the design's TOML is the *shape*; a stdlib TOML
loader is deferred — 3.10 has no ``tomllib``). ``AnalysisConfig`` is the
single source of truth and is constructed/overridden programmatically.

The ``LLMConfig`` here is deliberately attribute-compatible with the
enrichment one (``base_url``/``model_name``/``temperature``/
``max_tokens_per_call``/``timeout_seconds``) so the analysis layer reuses
the enrichment ``OllamaClient`` transport unchanged — only the *values*
differ (§5.4: temp 0.2 vs 0.1; §11: longer timeout, harder task).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class LLMConfig:
    # §11 [analysis.llm] (+ model identity)
    model_name: str = "qwen2.5:7b-instruct"
    temperature: float = 0.2              # §5.4: a touch of hypothesis creativity
    timeout_seconds: int = 60             # §11: longer than enrichment
    max_tokens_per_call: int = 1500       # §11: the LLM response reservation
    base_url: str = "http://localhost:11434"


@dataclass
class ContextConfig:
    # §11 [analysis.context] — windows/caps the §4.2 algorithm reads.
    surrounding_events_window_before: int = 50
    surrounding_events_window_after: int = 20
    max_surrounding_events_kept: int = 15
    max_related_templates: int = 5
    max_kb_excerpts: int = 3
    # §4.1 per-section token budgets (the table). Kept here so a smaller
    # model can shrink the whole picture coherently.
    sys_prompt_tokens: int = 600
    target_tokens: int = 200
    kb_tokens: int = 400
    stage_tokens: int = 300
    primary_tokens: int = 300
    surrounding_tokens: int = 1800
    related_tokens: int = 500
    output_spec_tokens: int = 600
    output_reservation_tokens: int = 800
    # §4.1: per-KB-entry and per-event render caps.
    kb_excerpt_tokens: int = 120
    event_body_chars: int = 150           # §4.2 step 5 render width
    followup_parent_ref_tokens: int = 80  # §4.4


@dataclass
class QualityConfig:
    # §11 [analysis.quality] — the §8.3 gates.
    min_hypothesis_chars: int = 10
    max_suggested_actions: int = 3
    reject_duplicate_hypotheses: bool = True


@dataclass
class ConfidenceConfig:
    # §11 [analysis.confidence] — thresholds for the §6.1 score→enum map.
    high_threshold: int = 6
    medium_threshold: int = 4
    low_threshold: int = 2
    # §6.2 backing cap (audit R4): confidence cannot exceed LOW without at
    # least one of kb_match / msg_id_known. Configurable so a deployment with
    # a sparse/empty KB can disable it; default on.
    require_backing_above_low: bool = True
    # Audit C3: a primary event whose parser_confidence exceeds this counts
    # as a "clean parse" and contributes +1 (see explain_confidence). 0.7
    # cleanly separates the tool-specific parsers (≈0.9–1.0) from the generic
    # fallback (≈0.6).
    parser_confidence_min: float = 0.7


@dataclass
class FollowupConfig:
    # §11 [analysis.followups] — the §9.2 limits.
    max_per_finding: int = 2
    inherit_confidence_ceiling: bool = True


@dataclass
class AnalysisConfig:
    # §11 [analysis]
    enabled: bool = True                  # master switch
    prompt_version: str = "v1"            # §5.3 — stored on every finding
    enable_followup_retrieval: bool = True  # §7.4 kill-switch
    report_path: str = "./{logfile}.report.md"  # §11

    # Off by default with zero overhead (every capture site is guarded).
    # On: the layer keeps a full per-target DebugTrace — prompts, raw LLM
    # responses, context decisions, the §6 confidence arithmetic — which
    # ``debug.render_debug`` turns into a `*.debug.md` (the §15 open-Q-2
    # "separate report.audit.md, on demand" idea, made concrete).
    debug: bool = False

    # §11 [analysis.budget]; smaller models reduce this (and §4.1 shrinks
    # surrounding-events first — see context.py).
    working_memory_budget_tokens: int = 5500

    llm: LLMConfig = field(default_factory=LLMConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    quality: QualityConfig = field(default_factory=QualityConfig)
    confidence: ConfidenceConfig = field(default_factory=ConfidenceConfig)
    followups: FollowupConfig = field(default_factory=FollowupConfig)

    # §8.4: invalid-JSON / schema-violation each get exactly one reformat
    # retry, then the target is marked failed. Quality-gate failures get
    # none (the design: "quality issues don't fix with retry").
    max_format_retries: int = 1
