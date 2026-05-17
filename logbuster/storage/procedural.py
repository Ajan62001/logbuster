"""Procedural memory — §6 of storage_design.md.

The §3 procedural stores: Drain3 trees, the enrichment cache, and the
**finding cache (§6.1, AUDIT G2)** — the one genuinely new store this layer
introduces. ``ProceduralDAO`` is the single door (§7); the new ``FindingCache``
is its own class mirroring ``enrichment.cache.EnrichmentCache`` exactly: a
per-model SQLite file, graceful degradation (a corrupt cache → "no cache
this run", never a crash — §6 / §12 "corrupt procedural cache").

§6.1 decision, made concrete here: findings *are* cached, with a **7-day
TTL** plus a ``prompt_version`` / model pin. Rationale (verbatim from the
doc): finding *quality* improves as prompts iterate during early dev, so a
stale finding is worse than a stale classification; once ``prompt_version``
stabilizes the version pins it and the TTL is moot. ``--force`` bypasses.

Scope note: the enrichment cache and Drain3 persistence already exist and
are owned by their layers (predating this doc). ``ProceduralDAO`` is the
unified door §7 specifies and §13 targets; in v1 it *delegates* to the
existing ``EnrichmentCache`` rather than re-routing the working clustering/
enrichment layers through storage (a larger refactor, deliberately deferred
— principle: add the layer, don't destabilize shipped ones).
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta

from ..analysis.schema import (Alternative, Confidence, Finding, FindingKind)
from ..enrichment.cache import EnrichmentCache
from ..enrichment.schema import Enrichment
from .config import StorageConfig


def _safe_model(model_name: str) -> str:
    """``qwen2.5:7b-instruct`` → filesystem-safe stem (identical rule to
    ``EnrichmentCache`` so the two caches sit side by side coherently)."""
    return "".join(c if c.isalnum() or c in "._-" else "_"
                   for c in model_name) or "model"


_FINDING_DDL = ("CREATE TABLE IF NOT EXISTS finding_cache ("
                "prompt_hash TEXT PRIMARY KEY, "
                "finding_json TEXT NOT NULL, "
                "prompt_version TEXT NOT NULL, "
                "created_at TEXT NOT NULL)")


def _finding_to_json(f: Finding) -> str:
    return json.dumps({
        "finding_id": f.finding_id, "kind": f.kind.value,
        "prompt_version": f.prompt_version, "model_name": f.model_name,
        "created_at": f.created_at.isoformat(),
        "triggered_by_finding_id": f.triggered_by_finding_id,
        "title": f.title, "summary": f.summary, "hypothesis": f.hypothesis,
        "suggested_actions": f.suggested_actions,
        "alternatives": [[a.hypothesis, a.reason] for a in f.alternatives],
        "confidence": f.confidence.value,
        "self_confidence": f.self_confidence,
        "kb_references": f.kb_references,
        "evidence_event_lines": f.evidence_event_lines,
        "related_event_ids": f.related_event_ids,
        "related_template_ids": f.related_template_ids,
        "stage": f.stage, "severity": f.severity,
        "line_range": list(f.line_range) if f.line_range else None,
        "used_followup_retrieval": f.used_followup_retrieval,
    })


def _finding_from_json(s: str) -> Finding:
    d = json.loads(s)
    return Finding(
        finding_id=d["finding_id"], kind=FindingKind(d["kind"]),
        prompt_version=d["prompt_version"], model_name=d["model_name"],
        created_at=datetime.fromisoformat(d["created_at"]),
        triggered_by_finding_id=d["triggered_by_finding_id"],
        title=d["title"], summary=d["summary"], hypothesis=d["hypothesis"],
        suggested_actions=list(d["suggested_actions"]),
        alternatives=[Alternative(h, r) for h, r in d["alternatives"]],
        confidence=Confidence(d["confidence"]),
        self_confidence=d["self_confidence"],
        kb_references=list(d["kb_references"]),
        evidence_event_lines=list(d["evidence_event_lines"]),
        related_event_ids=list(d["related_event_ids"]),
        related_template_ids=list(d["related_template_ids"]),
        stage=d["stage"], severity=d["severity"],
        line_range=tuple(d["line_range"]) if d["line_range"] else None,
        used_followup_retrieval=d["used_followup_retrieval"])


class FindingCache:
    """§6.1 / AUDIT G2. Per-model SQLite, keyed on ``prompt_hash``. A hit is
    only returned when unexpired (≤ TTL days), same ``prompt_version`` and
    same model. ``audit`` collects the §6.1 hit/miss/corrupt notes the
    acceptance criteria require to be observable."""

    def __init__(self, cache_dir: str, model_name: str, *,
                 ttl_days: int = 7, audit: list[str] | None = None) -> None:
        self.model_name = model_name
        self.ttl = timedelta(days=ttl_days)
        self.audit = audit if audit is not None else []
        self._disabled = False
        self._conn: sqlite3.Connection | None = None
        d = os.path.abspath(os.path.expanduser(cache_dir))
        self.path = os.path.join(d, f"{_safe_model(model_name)}.sqlite")
        try:
            os.makedirs(d, exist_ok=True)
            self._conn = sqlite3.connect(self.path)
            self._conn.execute(_FINDING_DDL)
            self._conn.commit()
        except (sqlite3.Error, OSError) as e:       # §12 corrupt/unwritable
            self._disabled = True
            self.audit.append(f"finding cache disabled (open failed: {e!r})")

    def get(self, prompt_hash: str, prompt_version: str,
            force: bool = False) -> Finding | None:
        """Return a cached ``Finding`` on a *valid* hit, else ``None``.
        ``--force`` (``force=True``) bypasses the cache entirely (§6.1)."""
        if force or self._disabled or self._conn is None:
            return None
        try:
            row = self._conn.execute(
                "SELECT finding_json, prompt_version, created_at FROM "
                "finding_cache WHERE prompt_hash=?", (prompt_hash,)
            ).fetchone()
        except sqlite3.Error as e:
            self._disable(f"read failed: {e!r}")
            return None
        if row is None:
            self.audit.append("finding_cache_miss")
            return None
        fj, pv, created = row
        if pv != prompt_version:                    # §6.1 version pin
            self.audit.append("finding_cache_miss (prompt_version changed)")
            return None
        try:
            age = datetime.now() - datetime.fromisoformat(created)
        except ValueError:
            return None
        if age > self.ttl:                          # §6.1 7-day TTL
            self.audit.append("finding_cache_miss (expired)")
            return None
        try:
            f = _finding_from_json(fj)
        except (ValueError, KeyError) as e:         # entry itself corrupt
            self.audit.append(f"finding cache entry corrupt, ignored: {e!r}")
            return None
        if f.model_name != self.model_name:         # §6.1 model pin
            self.audit.append("finding_cache_miss (model changed)")
            return None
        self.audit.append("finding_cache_hit")
        return f

    def put(self, prompt_hash: str, f: Finding) -> None:
        if self._disabled or self._conn is None:
            return
        try:
            self._conn.execute(
                "INSERT OR REPLACE INTO finding_cache VALUES (?,?,?,?)",
                (prompt_hash, _finding_to_json(f), f.prompt_version,
                 datetime.now().isoformat()))
            self._conn.commit()
        except sqlite3.Error as e:
            self._disable(f"write failed: {e!r}")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    def _disable(self, why: str) -> None:
        self._disabled = True
        self.audit.append(f"finding cache disabled ({why})")

    @staticmethod
    def clear(cache_dir: str, model_name: str | None = None) -> int:
        """``logagent cache clear --layer finding`` — symmetric with
        ``EnrichmentCache.clear``. Returns files removed."""
        d = os.path.abspath(os.path.expanduser(cache_dir))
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


class ProceduralDAO:
    """The §7 single door to procedural memory. Drain3 trees are a generic
    keyed blob store under the §3 ``drain3/`` path; the enrichment cache
    delegates to the existing per-model ``EnrichmentCache``; the finding
    cache is the new ``FindingCache`` (G2)."""

    def __init__(self, config: StorageConfig | None = None,
                 model_name: str = "qwen2.5:7b-instruct",
                 audit: list[str] | None = None) -> None:
        self.config = config or StorageConfig()
        self.model_name = model_name
        self.audit = audit if audit is not None else []
        self._enr: EnrichmentCache | None = None
        self._fnd: FindingCache | None = None

    # --- §6 Drain3 trees (generic blob store) -------------------------

    def _drain3_path(self, tool: str) -> str:
        return os.path.join(self.config.drain3_dir, f"{tool}.state")

    def load_drain3(self, tool: str) -> bytes | None:
        try:
            with open(self._drain3_path(tool), "rb") as fh:
                return fh.read()
        except OSError:
            return None                     # fresh / corrupt → start anew

    def save_drain3(self, tool: str, blob: bytes) -> None:
        os.makedirs(self.config.drain3_dir, exist_ok=True)
        with open(self._drain3_path(tool), "wb") as fh:
            fh.write(blob)

    # --- §6 enrichment cache (delegated) ------------------------------

    def _enrichment_cache(self) -> EnrichmentCache:
        if self._enr is None:
            self._enr = EnrichmentCache(
                self.config.enrichment_cache_dir, self.model_name, self.audit)
        return self._enr

    def get_enrichment_cache(self, key: str) -> Enrichment | None:
        return self._enrichment_cache().get(key)

    def put_enrichment_cache(self, key: str, e: Enrichment) -> None:
        self._enrichment_cache().put(key, e)

    # --- §6.1 finding cache (new, G2) ---------------------------------

    def _finding_cache(self) -> FindingCache:
        if self._fnd is None:
            self._fnd = FindingCache(
                self.config.finding_cache_dir, self.model_name,
                ttl_days=self.config.finding_cache_ttl_days,
                audit=self.audit)
        return self._fnd

    def get_finding_cache(self, prompt_hash: str, prompt_version: str,
                          force: bool = False) -> Finding | None:
        return self._finding_cache().get(prompt_hash, prompt_version, force)

    def put_finding_cache(self, prompt_hash: str, f: Finding) -> None:
        self._finding_cache().put(prompt_hash, f)

    def close(self) -> None:
        for c in (self._enr, self._fnd):
            if c is not None:
                c.close()
