"""Enrichment cache — §8 of enrichment_design.md.

Keyed on the *masked template string* (not raw events) plus model and
prompt version, so two different events that mine to the same template
share one entry, and a prompt/model change is automatically a cache miss
(§8.1, §8.5). One SQLite file per model (§8.2). Only successful (OK)
enrichments are written (§8.4). A corrupt cache file degrades to "no
cache this run" — it never crashes the pipeline (§8 / §10).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime

from .schema import Enrichment, EnrichmentStatus, SemanticCategory

_DDL = ("CREATE TABLE IF NOT EXISTS enrichment ("
        "cache_key TEXT PRIMARY KEY, "
        "enrichment_json TEXT, "
        "created_at TIMESTAMP)")


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _safe_model(model_name: str) -> str:
    """``qwen2.5:7b-instruct`` → a filesystem-safe stem."""
    return "".join(c if c.isalnum() or c in "._-" else "_"
                   for c in model_name) or "model"


def cache_key(template_str: str, model_name: str,
              prompt_version: str, tool: str) -> str:
    """The §8.1 content hash. Order and separators are part of the contract;
    changing them silently invalidates every existing entry."""
    h = hashlib.sha256()
    h.update(f"{template_str}|{model_name}|{prompt_version}|{tool}"
             .encode("utf-8", "replace"))
    return h.hexdigest()


class EnrichmentCache:
    """Per-model SQLite cache. ``audit`` collects the §8 hit/miss/corrupt
    notes the acceptance criteria require to be observable."""

    def __init__(self, cache_dir: str, model_name: str,
                 audit: list[str] | None = None) -> None:
        self.model_name = model_name
        self.audit = audit if audit is not None else []
        self._disabled = False
        self._conn: sqlite3.Connection | None = None
        d = _expand(cache_dir)
        self.path = os.path.join(d, f"{_safe_model(model_name)}.sqlite")
        try:
            os.makedirs(d, exist_ok=True)
            self._conn = sqlite3.connect(self.path)
            self._conn.execute(_DDL)
            self._conn.commit()
        except (sqlite3.Error, OSError) as e:     # §10 corrupt / unwritable
            self._disabled = True
            self.audit.append(
                f"enrich cache disabled (open failed: {e!r})")

    # --- §8.3 lookup ---------------------------------------------------

    def get(self, key: str) -> Enrichment | None:
        """Return a CACHED ``Enrichment`` on hit, else ``None``. A read
        error disables the cache for the rest of the run (§10)."""
        if self._disabled or self._conn is None:
            return None
        try:
            row = self._conn.execute(
                "SELECT enrichment_json FROM enrichment WHERE cache_key=?",
                (key,)).fetchone()
        except sqlite3.Error as e:
            self._disable(f"read failed: {e!r}")
            return None
        if row is None:
            return None
        try:
            d = json.loads(row[0])
            return Enrichment(
                template_id=d["template_id"],
                status=EnrichmentStatus.CACHED,
                confirmed_severity=d["confirmed_severity"],
                semantic_category=SemanticCategory(d["semantic_category"]),
                description=d["description"],
                is_root_cause_indicator=d["is_root_cause_indicator"],
                model_name=d["model_name"],
                prompt_version=d["prompt_version"],
                enriched_at=datetime.now(),
                cache_hit=True,
            )
        except (ValueError, KeyError) as e:       # entry itself corrupt
            self.audit.append(f"enrich cache entry corrupt, ignored: {e!r}")
            return None

    # --- §8.4 population ----------------------------------------------

    def put(self, key: str, e: Enrichment) -> None:
        """Persist a successful enrichment. SKIPPED/FAILED are never cached
        (§8.4) — callers must only pass OK records."""
        if self._disabled or self._conn is None:
            return
        if e.status is not EnrichmentStatus.OK:
            return
        payload = json.dumps({
            "template_id": e.template_id,
            "confirmed_severity": e.confirmed_severity,
            "semantic_category": e.semantic_category.value,
            "description": e.description,
            "is_root_cause_indicator": e.is_root_cause_indicator,
            "model_name": e.model_name,
            "prompt_version": e.prompt_version,
        })
        try:
            self._conn.execute(
                "INSERT OR REPLACE INTO enrichment VALUES (?,?,?)",
                (key, payload, datetime.now().isoformat()))
            self._conn.commit()
        except sqlite3.Error as e2:
            self._disable(f"write failed: {e2!r}")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def _disable(self, why: str) -> None:
        self._disabled = True
        self.audit.append(f"enrich cache disabled ({why})")

    # --- §8.5 manual invalidation -------------------------------------

    @staticmethod
    def clear(cache_dir: str, model_name: str | None = None) -> int:
        """`logagent cache clear --layer enrichment`. Removes one model's
        cache file, or every model's when ``model_name`` is None. Returns
        the number of files removed."""
        d = _expand(cache_dir)
        if not os.path.isdir(d):
            return 0
        removed = 0
        for fn in os.listdir(d):
            if not fn.endswith(".sqlite"):
                continue
            if model_name is not None and \
                    fn != f"{_safe_model(model_name)}.sqlite":
                continue
            try:
                os.remove(os.path.join(d, fn))
                removed += 1
            except OSError:
                pass
        return removed
