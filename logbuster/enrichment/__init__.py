"""logbuster.enrichment — enrichment layer (enrichment_design.md v0.1).

Per-template LLM classification on top of the clustering ``Template``
catalog: a confirmed severity, a semantic category, a one-line description,
and a root-cause-indicator flag. A classifier, not a detective (§1).
"""

from .cache import EnrichmentCache, cache_key
from .config import (BatchingConfig, EnrichmentConfig, LLMConfig,
                     TriageConfig)
from .layer import EnrichmentLayer
from .llm import (CallableLLMClient, LLMClient, LLMError, LLMTimeout,
                  LLMUnreachable, OllamaClient)
from .prompt import PROMPT_VERSION
from .schema import (Enrichment, EnrichmentStatus, SchemaError,
                     SemanticCategory, validate_enrichment)
from .triage import triage

__all__ = [
    "EnrichmentLayer",
    "EnrichmentConfig",
    "TriageConfig",
    "BatchingConfig",
    "LLMConfig",
    "Enrichment",
    "EnrichmentStatus",
    "SemanticCategory",
    "SchemaError",
    "validate_enrichment",
    "triage",
    "EnrichmentCache",
    "cache_key",
    "LLMClient",
    "OllamaClient",
    "CallableLLMClient",
    "LLMError",
    "LLMTimeout",
    "LLMUnreachable",
    "PROMPT_VERSION",
]
