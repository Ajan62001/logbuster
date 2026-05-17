"""Enrichment configuration — §9, §4.4 of enrichment_design.md.

As with ``ClusteringConfig``, v1 keeps configuration in code with the
documented defaults (the design's TOML is the *shape*; a TOML loader is
deferred — Python 3.10 has no stdlib ``tomllib``). ``EnrichmentConfig`` is
the single source of truth and can be constructed/overridden programmatically.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TriageConfig:
    # §9 [enrichment.triage]
    warn_count_threshold: int = 10        # WARN below this count → skip (§4)
    high_volume_threshold: int = 1000     # always enrich above this (§4.1)
    min_template_str_length: int = 10     # shorter than this → skip (§4.2)


def _default_batch_by_model() -> dict[str, int]:
    # §5.1: small models need smaller batches for reliable JSON.
    return {"llama3.2:3b": 5, "qwen2.5:7b-instruct": 10, "phi3:mini": 5}


@dataclass
class BatchingConfig:
    # §9 [enrichment.batching]
    default_batch_size: int = 10
    batch_size_by_model: dict[str, int] = field(
        default_factory=_default_batch_by_model)
    max_retries_per_batch: int = 2        # §5.4 stricter/split budget


@dataclass
class LLMConfig:
    # §9 [enrichment.llm] (+ model identity, which the cache key needs §8.1)
    model_name: str = "qwen2.5:7b-instruct"
    temperature: float = 0.1              # §6.5 classification wants determinism
    timeout_seconds: int = 30
    max_tokens_per_call: int = 2000
    # Ollama is the reference local backend; override for a different host.
    base_url: str = "http://localhost:11434"


@dataclass
class EnrichmentConfig:
    # §9 [enrichment]
    enabled: bool = True                  # master switch
    prompt_version: str = "v1"            # part of the cache key (§8.1)

    triage: TriageConfig = field(default_factory=TriageConfig)
    batching: BatchingConfig = field(default_factory=BatchingConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)

    # §9 [enrichment.cache]
    cache_path: str = "~/.logagent/enrichment_cache/"

    # §4.4 CLI overrides (bypass triage entirely).
    enrich_all: bool = False              # --enrich-all: enrich everything
    enrich_none: bool = False             # --enrich-none: skip the layer

    def batch_size(self) -> int:
        """Effective batch size for the configured model (§5.1)."""
        return self.batching.batch_size_by_model.get(
            self.llm.model_name, self.batching.default_batch_size)
