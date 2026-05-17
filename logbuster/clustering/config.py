"""Clustering configuration — §6, §11 of clustering_design.md.

v1 keeps configuration in code with the documented defaults (the design's
TOML is the *shape*; an actual TOML loader is deferred — Python 3.10 has no
stdlib ``tomllib``). ``ClusteringConfig`` is the single source of truth and
can be constructed/overridden programmatically.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field


@dataclass(frozen=True)
class MaskRule:
    """One §5 masking rule. ``scope`` is ``"generic"`` (all tools) or a tool
    name (e.g. ``"innovus"``). Order in the list IS the application order —
    most specific first (§5.3)."""
    name: str
    pattern: str
    replacement: str
    scope: str = "generic"


# §5.1 / §5.2 default masks, ordered most-specific → least-specific (§5.3)
# so the generic <NUM> mask never eats digits inside a coord/net/path first.
DEFAULT_MASKS: list[MaskRule] = [
    # --- generic, structured (most specific) ---
    MaskRule("ts", r"\b\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}\b",
             "<TS>"),
    # Linear (no nested quantifier): segments are word-ish runs split by /.
    MaskRule("path", r"(?<![\w/])/[\w.+-]+(?:/[\w.+-]+)+", "<PATH>"),
    MaskRule("uuid",
             r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
             r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "<UUID>"),
    MaskRule("hex", r"\b0x[0-9a-fA-F]+\b", "<HEX>"),
    MaskRule("ip", r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", "<IP>"),
    # --- innovus-specific (more specific than generic NUM) ---
    # inst (2+ slashes) is more specific than libcell (1 slash), so it must
    # run first (§5.3) — else "top/cpu/alu" would mask as <LIBCELL>/alu.
    MaskRule("inst", r"\b[A-Za-z_]\w*(?:/[A-Za-z_]\w*){2,}", "<INST>",
             "innovus"),
    MaskRule("libcell", r"\b[A-Za-z][\w.]*/[A-Za-z]\w+\b", "<LIBCELL>",
             "innovus"),
    MaskRule("coord",
             r"\(\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*\)",
             "<COORD>", "innovus"),
    MaskRule("net", r"\b[A-Za-z_]\w*(?:_\d+|\[\d+\])", "<NET>", "innovus"),
    MaskRule("cell", r"\b[A-Z]{2,}\d+[A-Z0-9_]*\b", "<CELL>", "innovus"),
    # --- generic, least specific (last) ---
    MaskRule("str", r'"[^"]{12,}"', "<STR>"),
    MaskRule("num", r"-?\b\d+(?:\.\d+)?(?:[eE][-+]?\d+)?\b", "<NUM>"),
]


@dataclass
class Drain3Params:
    sim_th: float = 0.5
    depth: int = 5
    max_children: int = 100
    max_clusters: int | None = None
    extra_delimiters: list[str] = field(default_factory=list)


def _default_drain3() -> dict[str, Drain3Params]:
    return {
        "innovus": Drain3Params(sim_th=0.5, depth=5),
        # §6/§8: looser for the noisier generic-parser input.
        "generic": Drain3Params(sim_th=0.4, depth=4),
    }


@dataclass
class ClusteringConfig:
    # §11
    high_volume_threshold: int = 1000
    truncate_body_chars: int = 10_000
    persistence_path: str = "~/.logagent/drain3/"
    max_age_days: int = 30
    save_interval_events: int = 100_000

    drain3: dict[str, Drain3Params] = field(default_factory=_default_drain3)
    masks: list[MaskRule] = field(default_factory=lambda: list(DEFAULT_MASKS))

    # Force the pure-stdlib fallback miner even if Drain3 is importable.
    force_fallback_miner: bool = False

    def for_tool(self, tool: str) -> Drain3Params:
        """Drain3 params for a tool, falling back to the generic block then
        to library defaults."""
        return (self.drain3.get(tool)
                or self.drain3.get("generic")
                or Drain3Params())

    def active_masks(self, tool: str) -> list[MaskRule]:
        """Masks applicable to ``tool`` (generic + that tool's), preserving
        the global most-specific-first order (§5.3)."""
        return [m for m in self.masks
                if m.scope == "generic" or m.scope == tool]

    def mask_config_hash(self, tool: str) -> str:
        """§7.4 invalidation key: a saved tree clustered with different masks
        must be discarded."""
        h = hashlib.sha256()
        for m in self.active_masks(tool):
            h.update(f"{m.name}\x1f{m.pattern}\x1f{m.replacement}\x1e"
                     .encode())
        p = self.for_tool(tool)
        h.update(f"sim={p.sim_th};depth={p.depth};"
                 f"mc={p.max_children}".encode())
        return h.hexdigest()[:16]
