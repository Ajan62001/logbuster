"""The clustering layer — §3, §8, §9 of clustering_design.md.

A generator transformer: ``Iterator[Event]`` in, the same events out with
``template_id``/``template_str`` filled. One Drain3 tree per tool, created
lazily. The ``Template`` catalog is the layer's product (§4).
"""

from __future__ import annotations

import zlib
from typing import Iterator

from ..schema import Event
from . import persistence as P
from .config import ClusteringConfig
from .masking import Masker
from .miner import MinerBackend, build_miner
from .template import TemplateCatalog

# Each tool gets a distinct id block so global ids are unique across tools
# and — because Drain3 cluster ids are preserved in a saved tree —
# deterministic/stable across runs without extra bookkeeping (§3, §7.5).
_BLOCK = 10_000_000
_TOOL_INDEX = {"innovus": 1, "generic": 2}


def _tool_block(tool: str) -> int:
    idx = _TOOL_INDEX.get(tool)
    if idx is None:
        # Deterministic for unknown tools (depends only on the name).
        idx = 3 + zlib.crc32(tool.encode()) % 900
    return idx * _BLOCK


class ClusteringLayer:
    def __init__(self, config: ClusteringConfig | None = None) -> None:
        self.config = config or ClusteringConfig()
        self.masker = Masker(self.config)
        self.catalog = TemplateCatalog(self.config.high_volume_threshold)
        self.miners: dict[str, MinerBackend] = {}
        self.audit: list[str] = []
        self._base = self.config.persistence_path
        self._seen = 0
        self._since_save = 0

    # --- §3 ------------------------------------------------------------

    def _miner_for(self, tool: str) -> MinerBackend:
        m = self.miners.get(tool)
        if m is None:                       # lazy: only when a tool appears
            m = build_miner(tool, self.config, self._base, self.audit)
            self.miners[tool] = m
        return m

    def process(self, events: Iterator[Event]) -> Iterator[Event]:
        for event in events:
            body = event.body
            if not body or body.isspace():       # §9 empty body
                event.template_id = None
                event.template_str = None
                yield event
                continue

            tool = event.tool
            masked = self.masker.mask(body, tool)
            try:
                cid, template = self._miner_for(tool).add(masked)
            except Exception as e:               # §9 miner failure
                self.audit.append(
                    f"cluster error @L{event.line_no} {tool}: {e!r}")
                event.template_id = None
                event.template_str = None
                yield event
                continue

            tid = _tool_block(tool) + cid
            event.template_id = tid
            event.template_str = template
            self.catalog.update(tid, cid, template, event)

            self._seen += 1
            self._since_save += 1
            if self._since_save >= self.config.save_interval_events:
                self._save_all("interval")       # §7.3 periodic checkpoint
                self._since_save = 0
            yield event

    def finalize(self) -> list:
        """Persist trees + return the catalog snapshot (§3/§4)."""
        self._save_all("finalize")
        return self.catalog.snapshot()

    def _save_all(self, why: str) -> None:
        for tool, miner in self.miners.items():
            try:
                miner.save()
                P.write_meta(self._base, tool,
                             self.config.mask_config_hash(tool),
                             fallback=(miner.backend == "fallback"))
            except Exception as e:               # never crash on save
                self.audit.append(f"save[{tool}] failed ({why}): {e!r}")

    # --- §7.4.1 manual invalidation -----------------------------------

    @staticmethod
    def clear_cache(tool: str,
                    config: ClusteringConfig | None = None) -> bool:
        cfg = config or ClusteringConfig()
        return P.clear_tool(cfg.persistence_path, tool)
