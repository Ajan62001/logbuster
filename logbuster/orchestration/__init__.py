"""logbuster.orchestration — the Orchestration layer (orchestration_design.md
v0.1, the closing/composition-root doc).

This is the *wiring*. It owns no novel runtime behavior (§1, §2 principle 1):
it loads one unified, validated config (§3), constructs every layer with its
dependencies (DI, no globals — §2 principle 3), provides the LLM client
abstraction every LLM-touching layer assumed (§5), owns operational logging
distinct from the agent audit log (§6), and drives the strictly sequential
preflight → parse → cluster → enrich → vector → analyze → render pipeline
(§4) with crash-resume against ``meta.last_phase_completed``.

Where the design deferred a decision *to* this layer it is decided here, not
invented (§2 principle 5); every such call is labelled ``DECISION`` in the
module that owns it and is overridable. Three reconciliations with the
already-shipped, frozen layers are documented at their sites:

* **Phase mapping** (``pipeline.py``): Storage commits four phases
  (``parse/cluster/enrich/analyze``); ``vector`` and ``render`` are
  idempotent/rebuildable post-steps of ``enrich``/``analyze`` and are not
  separately committed — exactly the properties the design states for them
  (§4 "Skipped ≠ completed", §7.5 re-hash). ``preflight`` is phase 0
  (no DB yet).
* **LLM client** (``llm.py``): §5.1's ``complete(*, layer, ...)`` is the
  conceptual contract; the shipped layers code against the frozen
  ``enrichment.llm.LLMClient`` seam (``complete(system, user) -> str``
  raising typed errors). Orchestration binds one per-layer adapter that does
  §5's model resolution + transport retry while remaining a drop-in for that
  seam — "add the layer, don't destabilise shipped ones".
* **Seeding / stages** (``pipeline.py``): deciding *what* to investigate is
  the (unwritten) agent loop's job; the pipeline reuses the same explicit
  stand-in seeder the shipped ``__main__`` documents. No shipped layer
  produces ``Stage`` rollups, so v1 leaves ``stages`` empty and reads stage
  context from the ``events.stage`` column via the DAO's documented fallback.
"""

from .config import (BudgetConfig, Config, ConfigError, LLMSettings,
                     LoggingConfig, OrchKBConfig, PipelineConfig, load_config)
from .llm import LLMResult, OrchestratedLLMClient, ping_model
from .oplog import OpLog, RedactingFormatter
from .agent_loop import AgentLoop, LoopOutcome
from .pipeline import (PHASE_PREFLIGHT, PHASE_RENDER, PHASE_VECTOR, Pipeline,
                       PipelineResult, PreflightError, target_prompt_hash)
from .seeding import Seeder, priority_score, target_identity

__all__ = [
    # config (§3)
    "Config",
    "ConfigError",
    "load_config",
    "LLMSettings",
    "PipelineConfig",
    "LoggingConfig",
    "BudgetConfig",
    "OrchKBConfig",
    # llm client (§5)
    "OrchestratedLLMClient",
    "LLMResult",
    "ping_model",
    # operational logging (§6)
    "OpLog",
    "RedactingFormatter",
    # pipeline (§4)
    "Pipeline",
    "PipelineResult",
    "PreflightError",
    "target_prompt_hash",
    "PHASE_PREFLIGHT",
    "PHASE_VECTOR",
    "PHASE_RENDER",
    # agent loop + causal seeding (§9.2 / §3.1)
    "AgentLoop",
    "LoopOutcome",
    "Seeder",
    "priority_score",
    "target_identity",
]
