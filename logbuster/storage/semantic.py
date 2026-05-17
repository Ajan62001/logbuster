"""Semantic memory — §5, §10, §12 of storage_design.md.

A shared, read-mostly SQLite DB (``~/.logagent/knowledge.db``) compiled from
the version-controlled ``knowledge/`` source. The YAML/MD files are the
source of truth; the DB is a derived artifact rebuilt wholesale by
``build_knowledge_db`` (the future ``logagent kb build``).

``SemanticDAO`` is a drop-in for ``analysis.memory.KnowledgeBase`` — the
SQLite backing that ``memory.py`` promised — so the Analysis layer's §4.2
step-3 lookups (by message id, by category, by stage) run unchanged on a
real KB. **An empty or corrupt KB is a first-class state** (§12 / Analysis
§12): every lookup returns nothing, ``is_empty()`` is ``True``, and the run
continues with reduced confidence rather than crashing. Storage never lets a
bad ``knowledge.db`` take down an analysis.

The KB *content model* is explicitly out of scope here (it is its own doc);
``build_knowledge_db`` therefore ships a deliberately minimal, tolerant v0.1
compiler for a flat-YAML message-id format and front-matter Markdown
runbooks — enough to make §5 concrete without a YAML dependency (the
codebase is pure-stdlib + optional drain3).
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime

from ..analysis.memory import KBEntry, KnowledgeBase
from .config import StorageConfig
from .schema import SEMANTIC_DDL, KBMessageID, KBRunbook


def _kb_text(meaning: str, causes: list[str], fix: str | None) -> str:
    """Render a message-id row into the single ``KBEntry.text`` blob the
    Analysis context builder embeds (§4.2 step 3)."""
    parts = [meaning.strip()]
    if causes:
        parts.append("Common causes: " + "; ".join(causes))
    if fix:
        parts.append("Typical fix: " + fix.strip())
    return "\n".join(parts)


class SemanticDAO(KnowledgeBase):
    """Read-only KB access. Open with :meth:`open`; a missing/corrupt DB
    yields an *empty* DAO (not an error) per §12."""

    def __init__(self, conn: sqlite3.Connection | None) -> None:
        self._c = conn                      # None → permanently-empty KB

    @classmethod
    def open(cls, config: StorageConfig | None = None,
             db_path: str | None = None) -> "SemanticDAO":
        path = db_path or (config or StorageConfig()).knowledge_db
        if not os.path.exists(path):
            return cls(None)                # §12: empty KB, run continues
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            # Touch both tables so a corrupt/incompatible file degrades now,
            # not mid-analysis.
            conn.execute("SELECT 1 FROM kb_message_ids LIMIT 1")
            conn.execute("SELECT 1 FROM kb_runbooks LIMIT 1")
        except sqlite3.Error:
            return cls(None)                # §12: corrupt → empty, no crash
        return cls(conn)

    # --- §7 SemanticDAO surface ---------------------------------------

    def lookup_message_id(self, mid: str) -> KBMessageID | None:
        r = self._one(
            "SELECT message_id, tool, severity_hint, meaning, "
            "common_causes, typical_fix, provisional, source_file, "
            "updated_at FROM kb_message_ids WHERE message_id=?", (mid,))
        if r is None:
            return None
        return KBMessageID(
            message_id=r[0], tool=r[1], severity_hint=r[2], meaning=r[3],
            common_causes=json.loads(r[4]) if r[4] else [],
            typical_fix=r[5], provisional=bool(r[6]), source_file=r[7],
            updated_at=datetime.fromisoformat(r[8]) if r[8] else None)

    def runbooks_by_category(self, cat: str, limit: int) -> list[KBRunbook]:
        return self._runbooks(
            "SELECT runbook_id, title, category, stage, body_md, "
            "source_file, updated_at FROM kb_runbooks WHERE category=? "
            "LIMIT ?", (cat, max(0, limit)))

    def runbooks_by_stage(self, stage: str, limit: int) -> list[KBRunbook]:
        return self._runbooks(
            "SELECT runbook_id, title, category, stage, body_md, "
            "source_file, updated_at FROM kb_runbooks WHERE stage=? "
            "LIMIT ?", (stage, max(0, limit)))

    # --- analysis.KnowledgeBase drop-in -------------------------------

    def lookup(self, message_id: str) -> KBEntry | None:
        m = self.lookup_message_id(message_id)
        if m is None:
            return None
        return KBEntry(
            ref_id=m.message_id,
            text=_kb_text(m.meaning, m.common_causes, m.typical_fix),
            category=None, stage=None, message_id=m.message_id)

    def lookup_by_category(self, category: str, limit: int) -> list[KBEntry]:
        return [KBEntry(ref_id=rb.runbook_id, text=rb.body_md,
                        category=rb.category, stage=rb.stage)
                for rb in self.runbooks_by_category(category, limit)]

    def lookup_by_stage(self, stage: str, limit: int) -> list[KBEntry]:
        return [KBEntry(ref_id=rb.runbook_id, text=rb.body_md,
                        category=rb.category, stage=rb.stage)
                for rb in self.runbooks_by_stage(stage, limit)]

    def exists(self, ref_id: str) -> bool:
        if self._c is None:
            return False
        return (self._one("SELECT 1 FROM kb_message_ids WHERE message_id=?",
                          (ref_id,)) is not None
                or self._one("SELECT 1 FROM kb_runbooks WHERE runbook_id=?",
                             (ref_id,)) is not None)

    def known_message_ids(self) -> set[str]:
        if self._c is None:
            return set()
        return {m for (m,) in self._c.execute(
            "SELECT message_id FROM kb_message_ids").fetchall()}

    def is_empty(self) -> bool:
        """§12: True when the KB file is absent, corrupt, or has no rows —
        the Analysis layer zeroes KB-based confidence and the report says so.
        """
        if self._c is None:
            return True
        for tbl in ("kb_message_ids", "kb_runbooks"):
            if self._one(f"SELECT 1 FROM {tbl} LIMIT 1") is not None:
                return False
        return True

    def close(self) -> None:
        if self._c is not None:
            try:
                self._c.close()
            except sqlite3.Error:
                pass

    # --- internals ----------------------------------------------------

    def _one(self, sql: str, params: tuple = ()):
        if self._c is None:
            return None
        try:
            return self._c.execute(sql, params).fetchone()
        except sqlite3.Error:
            return None

    def _runbooks(self, sql: str, params: tuple) -> list[KBRunbook]:
        if self._c is None:
            return []
        try:
            rows = self._c.execute(sql, params).fetchall()
        except sqlite3.Error:
            return []
        return [KBRunbook(
            runbook_id=r[0], title=r[1], category=r[2], stage=r[3],
            body_md=r[4], source_file=r[5],
            updated_at=datetime.fromisoformat(r[6]) if r[6] else None)
            for r in rows]


# --- the kb-build compiler (§5 / §10: wholesale rebuild) ------------------

def _parse_flat_yaml(text: str) -> list[dict]:
    """Minimal, tolerant flat-YAML reader for ``message_ids/*.yaml``.

    Supports exactly what the v0.1 message-id format needs: ``key: value``
    scalars and ``key:`` followed by ``- item`` list lines, with ``---`` as a
    multi-document separator. Not a general YAML parser — the KB content
    model is its own doc; this just makes §5 concrete dependency-free.
    """
    docs: list[dict] = []
    cur: dict = {}
    list_key: str | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        if line.strip() == "---":
            if cur:
                docs.append(cur)
            cur, list_key = {}, None
            continue
        if line.lstrip().startswith("- ") and list_key is not None:
            cur.setdefault(list_key, []).append(line.lstrip()[2:].strip())
            continue
        if ":" in line:
            key, _, val = line.partition(":")
            key, val = key.strip(), val.strip()
            if val == "":
                list_key = key
                cur.setdefault(key, [])
            else:
                list_key = None
                cur[key] = val.strip("'\"")
    if cur:
        docs.append(cur)
    return docs


def _parse_runbook(text: str, stem: str) -> dict:
    """Markdown with optional ``---`` front-matter (``key: value`` lines).
    No front-matter → id/title derived from the filename / first heading."""
    meta: dict = {}
    body = text
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                for fm in lines[1:i]:
                    if ":" in fm:
                        k, _, v = fm.partition(":")
                        meta[k.strip()] = v.strip().strip("'\"")
                body = "\n".join(lines[i + 1:]).strip()
                break
    rid = meta.get("runbook_id") or meta.get("id") or stem
    title = meta.get("title")
    if not title:
        for ln in body.splitlines():
            if ln.startswith("#"):
                title = ln.lstrip("#").strip()
                break
    return {"runbook_id": rid, "title": title or stem,
            "category": meta.get("category"), "stage": meta.get("stage"),
            "body_md": body}


def build_knowledge_db(source_dir: str, db_path: str) -> dict:
    """Compile ``knowledge/`` → ``knowledge.db`` (§5 / §10: read-mostly,
    rebuilt wholesale, no concurrent-write concern). Tolerant: a malformed
    source file is skipped (and reported) rather than failing the build —
    an absent/empty ``source_dir`` yields a valid *empty* KB. Returns a
    summary ``{message_ids, runbooks, skipped}``."""
    if os.path.exists(db_path):
        os.remove(db_path)
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    now = datetime.now().isoformat()
    skipped: list[str] = []
    n_mid = n_rb = 0
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.executescript(SEMANTIC_DDL)
            mid_dir = os.path.join(source_dir, "message_ids")
            if os.path.isdir(mid_dir):
                for fn in sorted(os.listdir(mid_dir)):
                    if not fn.endswith((".yaml", ".yml")):
                        continue
                    fp = os.path.join(mid_dir, fn)
                    try:
                        with open(fp, encoding="utf-8") as fh:
                            docs = _parse_flat_yaml(fh.read())
                        for d in docs:
                            if not d.get("message_id") or not d.get("meaning"):
                                raise ValueError("missing message_id/meaning")
                            conn.execute(
                                "INSERT OR REPLACE INTO kb_message_ids VALUES"
                                " (?,?,?,?,?,?,?,?,?)",
                                (d["message_id"], d.get("tool", ""),
                                 d.get("severity_hint"), d["meaning"],
                                 json.dumps(d.get("common_causes", [])),
                                 d.get("typical_fix"),
                                 1 if str(d.get("provisional",
                                                "")).lower() in
                                 ("1", "true", "yes") else 0,
                                 fn, now))
                            n_mid += 1
                    except (OSError, ValueError, sqlite3.Error) as e:
                        skipped.append(f"{fn}: {e!r}")
            rb_dir = os.path.join(source_dir, "runbooks")
            if os.path.isdir(rb_dir):
                for fn in sorted(os.listdir(rb_dir)):
                    if not fn.endswith(".md"):
                        continue
                    fp = os.path.join(rb_dir, fn)
                    try:
                        with open(fp, encoding="utf-8") as fh:
                            d = _parse_runbook(fh.read(),
                                               os.path.splitext(fn)[0])
                        conn.execute(
                            "INSERT OR REPLACE INTO kb_runbooks VALUES "
                            "(?,?,?,?,?,?,?)",
                            (d["runbook_id"], d["title"], d["category"],
                             d["stage"], d["body_md"], fn, now))
                        n_rb += 1
                    except (OSError, ValueError, sqlite3.Error) as e:
                        skipped.append(f"{fn}: {e!r}")
    finally:
        conn.close()
    return {"message_ids": n_mid, "runbooks": n_rb, "skipped": skipped}
