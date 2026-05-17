"""The unified config — §3 of orchestration_design.md.

Every prior doc defined a ``[layer]`` block in isolation and deferred both
the loader and the cross-block reconciliation here. This module is the
authoritative assembly:

* **Resolution order (§3.1):** ``./logagent.toml`` → ``~/.logagent/
  config.toml`` → built-in defaults, CLI flags overriding all. Lower
  precedence is merged *under* higher. Resolved once into a typed
  :class:`Config`; layers get the sub-slice they need, never the raw file.
* **Assembled schema (§3.2):** the existing per-layer dataclasses
  (``ClusteringConfig`` / ``EnrichmentConfig`` / ``AnalysisConfig`` /
  ``RetrievalConfig`` / ``StorageConfig``) are reused verbatim — orchestration
  never redefines a layer's contract — plus the four blocks nobody owned:
  ``[llm]`` (§5), ``[pipeline]`` (§4), ``[logging]`` (§6), ``[budget]`` /
  ``[knowledge_base]``.
* **Collision check (§3.3):** done here, in code, as the doc requires —
  ``high_volume_threshold`` is single-sourced in ``[clustering]`` and
  enrichment *reads it*; the working-memory budget is single-sourced per
  model in ``[llm]`` and Analysis/Retrieval reference it. These two were the
  only real cross-doc collisions; resolving them in one place removes the
  drift the clustering review flagged.

Bad config fails *here*, before the pipeline does any work (§2 principle 6):
an unknown key, a wrong-typed value, or an out-of-range number raises
:class:`ConfigError` with a specific message.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any

from ..analysis.config import AnalysisConfig
from ..clustering.config import ClusteringConfig
from ..enrichment.config import EnrichmentConfig
from ..retrieval.config import RetrievalConfig
from ..storage.config import StorageConfig, expand
from . import toml_min

# Per-layer names the §5.1 client routes on (``[llm.per_layer]`` keys). The
# pipeline binds each layer's adapter with one of these; resolution is the
# single mechanism behind audit A1 / Interaction §9.2 (§7.2).
LAYER_ENRICHMENT = "enrichment"
LAYER_ANALYSIS = "analysis"
LAYER_RETRIEVAL_INTENT = "retrieval_intent"
LAYER_CHAT = "chat"
KNOWN_LAYERS = frozenset({LAYER_ENRICHMENT, LAYER_ANALYSIS,
                          LAYER_RETRIEVAL_INTENT, LAYER_CHAT})

CWD_CONFIG = "logagent.toml"
USER_CONFIG = "~/.logagent/config.toml"


class ConfigError(ValueError):
    """A bad unified config. Raised at load (preflight phase 0, §4) so the
    run dies before the expensive parse — the concrete form of principle 6.
    The message names the offending block/key so it is actionable, the same
    stance the storage error hierarchy takes."""


def _default_per_model_budget() -> dict[str, int]:
    # §3.3 DECISION: the single source for "how big is this model's safe
    # working window", replacing the three independent knobs (Agent §2.1,
    # Analysis §11, Retrieval §11) that could silently drift apart. One value
    # per model; Analysis and Retrieval both reference it for their resolved
    # model. Numbers track the per-layer defaults the docs already shipped
    # (7B ≈ 5500/5000 → unified 5500; smaller models scale down so §4.1 /
    # §8.2 shrink coherently rather than truncate hard).
    return {
        "qwen2.5:7b-instruct": 5500,
        "llama3.2:3b": 3000,
        "phi3:mini": 2500,
    }


@dataclass
class LLMSettings:
    """``[llm]`` — the shared client config nobody owned (§5). Empty
    ``per_layer`` ⇒ every layer uses ``default_model`` (§7.2)."""

    base_url: str = "http://localhost:11434"
    default_model: str = "qwen2.5:7b-instruct"
    request_timeout_s: int = 60
    max_retries: int = 2                       # §5.1 transport retry budget
    retry_backoff_s: float = 0.5               # §5.1 backoff base
    # §3.2 [llm.per_layer]: layer name → model. Empty ⇒ default everywhere.
    per_layer: dict[str, str] = field(default_factory=dict)
    # §3.3: the model → working-memory-budget single source.
    working_memory_budget_by_model: dict[str, int] = field(
        default_factory=_default_per_model_budget)

    def model_for(self, layer: str) -> str:
        """§5.1 / §7.2: per-layer resolution, by layer name. The *only* place
        a layer's model is decided — layers just pass their name."""
        return self.per_layer.get(layer, self.default_model)

    def working_memory_for(self, model: str, fallback: int) -> int:
        """§3.3: the safe window for ``model``; ``fallback`` (the layer's own
        documented default) when the model is not tabulated, so an unknown
        model degrades to a sane value rather than a guess."""
        return self.working_memory_budget_by_model.get(model, fallback)


@dataclass
class PipelineConfig:
    """``[pipeline]`` — the §4 contract. ``phases`` is the fixed v1 order and
    is *not* user-reorderable (v1 is strictly sequential, §2 principle 4); it
    is surfaced for introspection/`--json`. ``stop_after`` halts after a
    named phase (debugging)."""

    # The full §4 logical order. Storage commits the middle four; ``preflight``
    # is phase 0 (no DB) and ``vector``/``render`` are idempotent post-steps
    # (see pipeline.py — the documented phase-mapping DECISION).
    phases: list[str] = field(default_factory=lambda: [
        "preflight", "parse", "cluster", "enrich",
        "vector", "analyze", "render"])
    stop_after: str = ""

    def __post_init__(self) -> None:
        if self.stop_after and self.stop_after not in self.phases:
            raise ConfigError(
                f"[pipeline].stop_after={self.stop_after!r} is not one of "
                f"{self.phases}")


@dataclass
class LoggingConfig:
    """``[logging]`` — operational logging (§6), never the audit log.
    ``redact_prompts`` defaults **on**: EDA logs are customer-confidential and
    operational logs are the likeliest accidental exfiltration path (§6
    DECISION)."""

    level: str = "info"                        # error|warn|info|debug
    file: str = ""                             # empty ⇒ stderr only
    redact_prompts: bool = True                # §6 DECISION (confidential)

    def __post_init__(self) -> None:
        lv = self.level.lower()
        if lv not in ("error", "warn", "info", "debug"):
            raise ConfigError(
                f"[logging].level must be error|warn|info|debug, "
                f"got {self.level!r}")
        self.level = lv


@dataclass
class BudgetConfig:
    """``[budget]`` — the agent-doc budgets the agent loop will own (Agent
    §4.3, unwritten). v1 exposes only what the shipped stand-in seeder needs:
    a cap on seed targets (the same ``--analyze-max`` the shipped CLI has).
    The full budget surface lands with the agent doc; this is the minimal,
    honest slice."""

    seed_targets_max: int = 25                 # shipped CLI's --analyze-max
    # 0 ⇒ unlimited (analyze the whole queue). > 0 caps findings produced in
    # one run; the rest of the queue is persisted to ``pending_targets`` and
    # ``logagent continue`` resumes it (§7.1). The real, richer budget surface
    # is the agent doc's (Agent §4.3, unwritten) — this is the minimal honest
    # knob that makes budget-exhaustion + resume exercisable in v1.
    max_findings: int = 0

    def __post_init__(self) -> None:
        if self.seed_targets_max < 1:
            raise ConfigError(
                f"[budget].seed_targets_max must be >= 1, "
                f"got {self.seed_targets_max}")
        if self.max_findings < 0:
            raise ConfigError(
                f"[budget].max_findings must be >= 0, "
                f"got {self.max_findings}")


@dataclass
class OrchKBConfig:
    """``[knowledge_base]`` — KB compile source + session-file cap (§7.4).
    ``max_sessions`` caps ``~/.logagent/sessions/``; oldest beyond the cap are
    deleted on save (§7.4 DECISION: capped, never age-expired — a saved
    investigation must not vanish merely for being old)."""

    source_dir: str = "knowledge"              # version-controlled KB source
    max_sessions: int = 50                     # §7.4 cap

    def __post_init__(self) -> None:
        if self.max_sessions < 1:
            raise ConfigError(
                f"[knowledge_base].max_sessions must be >= 1, "
                f"got {self.max_sessions}")


@dataclass
class Config:
    """The one resolved config. Constructed by :func:`load_config`; treat as
    immutable after — layers receive their sub-slice, never the raw file
    (§3.1). ``schema_version`` ties ``--json`` stability to the already-
    versioned DB schema (§7.3) rather than inventing a second scheme."""

    llm: LLMSettings = field(default_factory=LLMSettings)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    knowledge_base: OrchKBConfig = field(default_factory=OrchKBConfig)

    clustering: ClusteringConfig = field(default_factory=ClusteringConfig)
    enrichment: EnrichmentConfig = field(default_factory=EnrichmentConfig)
    analysis: AnalysisConfig = field(default_factory=AnalysisConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)

    # Provenance (operational logging / `--json`): which files actually
    # contributed, lowest→highest precedence.
    sources: list[str] = field(default_factory=list)

    # --- §3.3 collision resolution + per-layer model wiring -----------

    def resolve(self) -> "Config":
        """Apply the §3.3 single-sourcing and push the §5.1/§7.2 per-layer
        model resolution down into the layer configs (their caches/finding
        pins key on ``llm.model_name``, so it must be the resolved model).
        Idempotent; called once at the end of :func:`load_config`."""
        # §3.3 collision 1: high_volume_threshold lives in [clustering];
        # [enrichment] *reads it* — not a second independent knob. This is
        # the latent drift the clustering review flagged, removed.
        self.enrichment.triage.high_volume_threshold = \
            self.clustering.high_volume_threshold

        # §5.1/§7.2: resolve each layer's model and push it + base_url into
        # the layer LLMConfig (model_name pins the enrichment/finding caches;
        # base_url must agree with [llm]). Transport retry/timeout stays in
        # the orchestration client (§5.1) — the layer LLMConfig values become
        # advisory once a client is injected.
        em = self.llm.model_for(LAYER_ENRICHMENT)
        am = self.llm.model_for(LAYER_ANALYSIS)
        rm = self.llm.model_for(LAYER_RETRIEVAL_INTENT)
        self.enrichment.llm.model_name = em
        self.enrichment.llm.base_url = self.llm.base_url
        self.analysis.llm.model_name = am
        self.analysis.llm.base_url = self.llm.base_url
        self.retrieval.intent.llm.model_name = rm
        self.retrieval.intent.llm.base_url = self.llm.base_url

        # §3 "one tree": every prior config.py says its cache path is a
        # placeholder "deferred to orchestration"; §3 states the shared state
        # is *one tree* under the storage root ("kept consistent with the
        # paths the clustering / enrichment layers already use … so the §3
        # tree is one tree"). Orchestration is where that consolidation
        # lands — bind the per-layer procedural paths to the storage root's
        # derived dirs so a single ``[storage].root`` moves the whole tree
        # (and makes runs hermetically isolatable).
        self.enrichment.cache_path = self.storage.enrichment_cache_dir
        self.clustering.persistence_path = self.storage.drain3_dir

        # §3.3 collision 2: the working-memory budget, single-sourced per
        # model in [llm], referenced by Analysis and Retrieval (was three
        # knobs that could drift — Agent §2.1 / Analysis §11 / Retrieval §11).
        self.analysis.working_memory_budget_tokens = \
            self.llm.working_memory_for(
                am, self.analysis.working_memory_budget_tokens)
        self.retrieval.working_memory_budget_tokens = \
            self.llm.working_memory_for(
                rm, self.retrieval.working_memory_budget_tokens)
        return self

    @property
    def schema_version(self) -> int:
        """§7.3: ``--json`` is stable within this version; the JSON carries
        it so CI consumers can assert. Tied to the DB ``SCHEMA_VERSION``
        (Storage §8) — one versioning scheme, not two."""
        from ..storage import SCHEMA_VERSION
        return SCHEMA_VERSION


# --- loading --------------------------------------------------------------

# §3.2: each top-level TOML table maps to a Config attribute. Explicit, not
# reflective-on-the-name — an unknown *table* must fail loud just like an
# unknown key (principle 6), and this list doubles as the schema's index.
_TABLE_TO_ATTR = {
    "llm": "llm",
    "pipeline": "pipeline",
    "logging": "logging",
    "budget": "budget",
    "knowledge_base": "knowledge_base",
    "clustering": "clustering",
    "enrichment": "enrichment",
    "analysis": "analysis",
    "retrieval": "retrieval",
    "storage": "storage",
}


def load_config(cli_overrides: dict[str, Any] | None = None, *,
                cwd_dir: str | None = None,
                user_path: str | None = None,
                explicit_path: str | None = None) -> Config:
    """Resolve the unified config per §3.1.

    ``cli_overrides`` is ``{table: {key: value}}`` (highest precedence).
    ``explicit_path`` (``--config FILE``) replaces the cwd file. Returns a
    fully resolved, collision-checked :class:`Config`; raises
    :class:`ConfigError` on any problem so phase 0 can fail before phase 1.
    """
    cfg = Config()
    cwd_dir = cwd_dir if cwd_dir is not None else os.getcwd()
    user = expand(user_path or USER_CONFIG)
    cwd = (expand(explicit_path) if explicit_path
           else os.path.join(os.path.abspath(cwd_dir), CWD_CONFIG))

    # Lowest → highest: user file, then cwd/explicit file, then CLI.
    for path in (user, cwd):
        if os.path.isfile(path):
            try:
                data = toml_min.load(path)
            except (toml_min.TomlError, OSError) as e:
                raise ConfigError(f"{path}: {e}") from e
            _merge(cfg, data, origin=path)
            cfg.sources.append(path)

    if cli_overrides:
        _merge(cfg, cli_overrides, origin="<cli>")
        cfg.sources.append("<cli>")

    # Re-run the dataclass validators that __post_init__ enforces (merging
    # set fields after construction bypassed them). A bad merged value must
    # still fail at load, not at use.
    _revalidate(cfg)
    return cfg.resolve()


def _merge(cfg: Config, data: dict[str, Any], *, origin: str) -> None:
    for table, body in data.items():
        attr = _TABLE_TO_ATTR.get(table)
        if attr is None:
            raise ConfigError(
                f"{origin}: unknown config table [{table}] "
                f"(known: {', '.join(sorted(_TABLE_TO_ATTR))})")
        if not isinstance(body, dict):
            raise ConfigError(
                f"{origin}: [{table}] must be a table, got {type(body).__name__}")
        _apply(getattr(cfg, attr), body, f"{origin}:[{table}]")


def _apply(obj: Any, data: dict[str, Any], where: str) -> None:
    """Set ``data`` onto a dataclass instance, recursing into dataclass-valued
    fields (sub-tables like ``[enrichment.triage]``). Unknown keys and
    type-incompatible values raise :class:`ConfigError` — config typos must
    not pass silently into the pipeline."""
    fld = {f.name: f for f in fields(obj)}
    for key, val in data.items():
        if key not in fld:
            raise ConfigError(
                f"{where}: unknown key {key!r} "
                f"(known: {', '.join(sorted(fld))})")
        cur = getattr(obj, key)
        if is_dataclass(cur) and not isinstance(cur, type):
            if not isinstance(val, dict):
                raise ConfigError(
                    f"{where}.{key} is a sub-table; expected a "
                    f"[...] block, got a scalar")
            _apply(cur, val, f"{where}.{key}")
            continue
        setattr(obj, key, _coerce(cur, val, f"{where}.{key}"))


def _coerce(current: Any, val: Any, where: str) -> Any:
    """Type-check ``val`` against the field's existing (default) value. TOML
    only yields str/int/float/bool/list; we accept int→float widening and a
    flat dict/list of scalars, and reject everything else loudly."""
    # Dataclass-valued containers (clustering.drain3, .masks) are code-only
    # in v1 — every layer's config.py says so. Refuse rather than mishandle.
    if isinstance(current, dict):
        if not isinstance(val, dict):
            raise ConfigError(f"{where}: expected a table/dict")
        if any(is_dataclass(v) and not isinstance(v, type)
               for v in current.values()):
            raise ConfigError(
                f"{where}: not TOML-configurable in v1 "
                f"(set programmatically)")
        return dict(val)
    if isinstance(current, list):
        if not isinstance(val, list):
            raise ConfigError(f"{where}: expected an array")
        if any(is_dataclass(v) and not isinstance(v, type)
               for v in current):
            raise ConfigError(
                f"{where}: not TOML-configurable in v1 "
                f"(set programmatically)")
        return list(val)
    if isinstance(current, bool):               # bool before int (bool⊂int)
        if not isinstance(val, bool):
            raise ConfigError(f"{where}: expected true/false, got {val!r}")
        return val
    if isinstance(current, int):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ConfigError(f"{where}: expected an integer, got {val!r}")
        if isinstance(val, float) and not val.is_integer():
            raise ConfigError(f"{where}: expected an integer, got {val!r}")
        return int(val)
    if isinstance(current, float):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ConfigError(f"{where}: expected a number, got {val!r}")
        return float(val)
    if isinstance(current, str):
        if not isinstance(val, str):
            raise ConfigError(f"{where}: expected a string, got {val!r}")
        return val
    if current is None:                         # optional field, no type hint
        return val
    raise ConfigError(f"{where}: unsupported field type "
                      f"{type(current).__name__}")


def _revalidate(cfg: Config) -> None:
    """``__post_init__`` ran at *construction*; merged values bypass it. Re-run
    each block's validator so a bad merged value still fails at load."""
    for obj in _all_dataclasses(cfg):
        post = getattr(type(obj), "__post_init__", None)
        if post is not None:
            try:
                post(obj)
            except (ValueError, ConfigError) as e:
                raise ConfigError(str(e)) from e


def _all_dataclasses(root: Any):
    seen: list[Any] = []
    stack = [root]
    while stack:
        o = stack.pop()
        if is_dataclass(o) and not isinstance(o, type):
            seen.append(o)
            for f in dataclasses.fields(o):
                stack.append(getattr(o, f.name))
    return seen
