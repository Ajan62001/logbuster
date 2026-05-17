"""Storage configuration — §3, §10, §11 of storage_design.md.

Same convention as every other layer's ``config.py``: v1 keeps configuration
in code with the documented defaults (a stdlib TOML loader is deferred —
3.10 has no ``tomllib``). ``StorageConfig`` is the single source of truth and
is constructed/overridden programmatically.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# §3 file layout: shared state lives here; per-log artifacts sit next to the
# log. Kept consistent with the paths the clustering / enrichment layers
# already use (``~/.logagent/drain3/`` etc.) so the §3 tree is one tree.
DEFAULT_ROOT = "~/.logagent"


def expand(path: str) -> str:
    """Absolute, ``~``-expanded — the same helper the clustering/enrichment
    persistence modules use, kept identical so paths resolve the same way."""
    return os.path.abspath(os.path.expanduser(path))


@dataclass
class StorageConfig:
    # §3: the shared-state root. Episodic DBs do *not* live here — they sit
    # next to the log (``<logfile>.db``); only semantic/procedural do.
    root: str = DEFAULT_ROOT

    # §11 sizing lever. INFO/DEBUG events store ``body`` only by default and
    # reconstruct ``raw_text`` from the file by ``line_no`` when a context
    # read needs it (``raw_text`` dominates a 50M-row DB's size).
    #   always        — store raw_text for every event
    #   non_info_only — store raw_text except for INFO/DEBUG (default)
    #   never          — never store raw_text; always reconstruct
    store_raw_text: str = "non_info_only"

    # §11: bulk insert in transactions of this many rows (target ≥100k/sec).
    bulk_insert_batch: int = 10_000

    # §10: WAL gives reasonable read-during-write within the single writer.
    journal_mode: str = "WAL"

    # §6.1 (AUDIT G2): finding-cache TTL. Stale findings are worse than stale
    # classifications while prompts iterate; once prompt_version stabilizes
    # the version pins it and the TTL is moot.
    finding_cache_ttl_days: int = 7

    def __post_init__(self) -> None:
        if self.store_raw_text not in ("always", "non_info_only", "never"):
            raise ValueError(
                f"store_raw_text must be always|non_info_only|never, "
                f"got {self.store_raw_text!r}")

    # --- §3 derived shared paths --------------------------------------

    @property
    def root_dir(self) -> str:
        return expand(self.root)

    @property
    def knowledge_db(self) -> str:
        return os.path.join(self.root_dir, "knowledge.db")

    @property
    def drain3_dir(self) -> str:
        return os.path.join(self.root_dir, "drain3")

    @property
    def enrichment_cache_dir(self) -> str:
        return os.path.join(self.root_dir, "enrichment_cache")

    @property
    def finding_cache_dir(self) -> str:
        return os.path.join(self.root_dir, "finding_cache")

    @property
    def sessions_dir(self) -> str:
        return os.path.join(self.root_dir, "sessions")

    @staticmethod
    def episodic_db_path(logfile_path: str) -> str:
        """§3: ``<logfile>.db`` next to the log, not under the root."""
        return f"{expand(logfile_path)}.db"
