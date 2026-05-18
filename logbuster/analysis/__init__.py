"""logbuster.analysis — analysis / RCA layer (analysis_design.md v0.1).

Turns one investigation target into one trustworthy ``Finding``: context
construction (§4) → a guarded LLM call (§5, §8) → computed confidence (§6) →
bounded follow-up retrieval (§7) → follow-up targets (§9), with a
deterministic Markdown report (§10). A detective with a non-fallible frame,
not a chatbot (design principle 2).

The episodic/semantic memory it reads is exposed through DAO ABCs
(``EpisodicMemory`` / ``KnowledgeBase``) with in-memory reference impls, and
the LLM transport is reused from the enrichment layer. So, like the rest of
the codebase, the whole layer runs with no database and no model.
"""

from ..enrichment.llm import (CallableLLMClient, LLMClient, LLMError,
                              LLMTimeout, LLMUnreachable, OllamaClient)
from .config import (AnalysisConfig, ConfidenceConfig, ContextConfig,
                     FollowupConfig, LLMConfig, QualityConfig)
from .confidence import (apply_backing_cap, clamp_to_ceiling,
                         compute_confidence, explain_confidence)
from .context import BuiltContext, build_context, estimate_tokens
from .causality import (CausalChain, CausalEdge, CausalGraph, CausalNode,
                        build_causal_graph)
from .debug import DebugRecord, DebugTrace, LLMCall, render_debug
from .followups import generate_followups
from .layer import AnalysisLayer, AnalysisResult
from .memory import (EpisodicMemory, FileMeta, InMemoryEpisodicMemory,
                     InMemoryKnowledgeBase, KBEntry, KnowledgeBase,
                     StageInfo, StageSummary, episodic_from_enrichments)
from .prompt import PROMPT_VERSION, build_system_prompt
from .report import ReportStats, render_report
from .schema import (ANALYSIS_SCHEMA_VERSION, Alternative, Confidence,
                     Finding, FindingKind, FindingStatus, SchemaError,
                     Target, validate_finding)
from .validation import normalize_hypothesis, validate_response

__all__ = [
    # schema / contract
    "Target",
    "Finding",
    "FindingKind",
    "FindingStatus",
    "Confidence",
    "Alternative",
    "SchemaError",
    "validate_finding",
    "ANALYSIS_SCHEMA_VERSION",
    # config
    "AnalysisConfig",
    "LLMConfig",
    "ContextConfig",
    "QualityConfig",
    "ConfidenceConfig",
    "FollowupConfig",
    # memory seam
    "EpisodicMemory",
    "KnowledgeBase",
    "InMemoryEpisodicMemory",
    "InMemoryKnowledgeBase",
    "episodic_from_enrichments",
    "KBEntry",
    "StageSummary",
    "StageInfo",
    "FileMeta",
    # pipeline pieces
    "build_context",
    "BuiltContext",
    "estimate_tokens",
    "build_system_prompt",
    "PROMPT_VERSION",
    "compute_confidence",
    "explain_confidence",
    "apply_backing_cap",
    "clamp_to_ceiling",
    "validate_response",
    "normalize_hypothesis",
    "generate_followups",
    "render_report",
    "ReportStats",
    "build_causal_graph",
    "CausalGraph",
    "CausalNode",
    "CausalEdge",
    "CausalChain",
    "render_debug",
    "DebugTrace",
    "DebugRecord",
    "LLMCall",
    # layer + transport
    "AnalysisLayer",
    "AnalysisResult",
    "LLMClient",
    "OllamaClient",
    "CallableLLMClient",
    "LLMError",
    "LLMTimeout",
    "LLMUnreachable",
]
