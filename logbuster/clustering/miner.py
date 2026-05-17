"""Template-mining backends — §1, §7, §9 of clustering_design.md.

Primary backend is Drain3 (the design's engine). A pure-stdlib
``FallbackMiner`` implements the same tiny interface so the layer keeps
working — never crashes — when Drain3 is absent, forced off, or its saved
state is corrupt (§9). Both expose: ``add(masked) -> (cluster_id, template)``
and ``save()``.
"""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod

from . import persistence as P
from .config import ClusteringConfig

try:  # Drain3 is the documented engine; degrade gracefully if missing.
    from drain3 import TemplateMiner
    from drain3.file_persistence import FilePersistence
    from drain3.template_miner_config import TemplateMinerConfig
    _HAVE_DRAIN3 = True
except Exception:  # pragma: no cover - exercised only without drain3
    _HAVE_DRAIN3 = False


class MinerBackend(ABC):
    backend: str

    @abstractmethod
    def add(self, masked: str) -> tuple[int, str]:
        """Return (drain_cluster_id, mined_template) for a masked body."""

    @abstractmethod
    def save(self) -> None:
        """Persist procedural memory."""


class Drain3Miner(MinerBackend):
    backend = "drain3"

    def __init__(self, tool: str, config: ClusteringConfig,
                 state_file: str | None) -> None:
        p = config.for_tool(tool)
        c = TemplateMinerConfig()
        c.drain_sim_th = p.sim_th
        c.drain_depth = p.depth
        c.drain_max_children = p.max_children
        c.drain_max_clusters = p.max_clusters
        c.drain_extra_delimiters = list(p.extra_delimiters)
        # We pre-mask (§5); keep Drain3 from re-masking/parametrizing so our
        # placeholders stay literal, stable tokens.
        c.parametrize_numeric_tokens = False
        c.masking_instructions = []
        self._handler = (FilePersistence(state_file)
                         if state_file is not None else None)
        # Critical: build WITHOUT a persistence handler. Drain3 otherwise
        # jsonpickle-serializes the whole tree on *every* cluster change
        # (O(N^2), ~6K ev/s on real logs). §7.3 wants saves only at
        # finalize/interval — so we own persistence and attach the handler
        # transiently for load/save just below.
        self._miner = TemplateMiner(persistence_handler=None, config=c)
        if self._handler is not None and state_file and \
                os.path.exists(state_file):
            self._miner.persistence_handler = self._handler
            try:
                self._miner.load_state()        # raises if corrupt → §9
            finally:
                self._miner.persistence_handler = None

    def add(self, masked: str) -> tuple[int, str]:
        r = self._miner.add_log_message(masked)
        return r["cluster_id"], r["template_mined"]

    def save(self) -> None:
        if self._handler is None:
            return
        self._miner.persistence_handler = self._handler
        try:
            self._miner.save_state("clustering checkpoint")
        finally:
            self._miner.persistence_handler = None


class FallbackMiner(MinerBackend):
    """Minimal token-wildcarding miner: cluster by (first token, token
    count); within a cluster, positions that vary collapse to ``<*>``.
    Coarser than Drain3 but deterministic, dependency-free, and stable."""

    backend = "fallback"

    def __init__(self, state_file: str | None) -> None:
        self._state_file = state_file
        self._next = 1
        self._key_to_id: dict[str, int] = {}
        self._tokens: dict[int, list[str]] = {}
        self._template: dict[int, str] = {}
        if state_file and os.path.exists(state_file):
            try:
                with open(state_file) as f:
                    s = json.load(f)
                self._next = s["next"]
                self._key_to_id = s["key_to_id"]
                self._tokens = {int(k): v for k, v in s["tokens"].items()}
                self._template = {int(k): v
                                  for k, v in s["template"].items()}
            except (OSError, ValueError, KeyError):
                pass  # §9 corrupt → start fresh

    def add(self, masked: str) -> tuple[int, str]:
        toks = masked.split()
        key = f"{toks[0] if toks else ''}\x1f{len(toks)}"
        cid = self._key_to_id.get(key)
        if cid is None:
            cid = self._next
            self._next += 1
            self._key_to_id[key] = cid
            self._tokens[cid] = toks
            self._template[cid] = masked
        else:
            base = self._tokens[cid]
            merged = [a if a == b else "<*>"
                      for a, b in zip(base, toks)]
            self._tokens[cid] = merged
            self._template[cid] = " ".join(merged)
        return cid, self._template[cid]

    def save(self) -> None:
        if not self._state_file:
            return
        with open(self._state_file, "w") as f:
            json.dump({"next": self._next, "key_to_id": self._key_to_id,
                       "tokens": self._tokens, "template": self._template}, f)


def build_miner(tool: str, config: ClusteringConfig, base_dir: str,
                audit: list[str]) -> MinerBackend:
    """Construct a tool's miner, applying §7 load/invalidation and the §9
    corrupt-state fallback. ``audit`` collects human-readable notes."""
    use_drain3 = _HAVE_DRAIN3 and not config.force_fallback_miner
    fallback = not use_drain3
    P.ensure_dir(base_dir)
    state_file, _ = P.tool_paths(base_dir, tool, fallback=fallback)
    mask_hash = config.mask_config_hash(tool)

    load, reason = P.should_load(base_dir, tool, mask_hash,
                                 config.max_age_days, fallback=fallback)
    audit.append(f"miner[{tool}] backend="
                 f"{'drain3' if use_drain3 else 'fallback'} state={reason}")

    if not use_drain3:
        return FallbackMiner(state_file)

    try:
        return Drain3Miner(tool, config, state_file)
    except Exception as e:  # §9 corrupt persistence → fresh tree, no crash
        audit.append(f"miner[{tool}] corrupt state discarded ({e!r})")
        P.clear_tool(base_dir, tool)
        return Drain3Miner(tool, config, state_file)
