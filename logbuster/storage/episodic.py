"""Episodic memory — §4, §7, §9, §10, §11 of storage_design.md.

One SQLite DB per analyzed log (``<logfile>.db``). ``EpisodicDAO`` is the
*only* door to it (§2 principle 2 — no raw SQL anywhere else). It does three
jobs:

* **Lifecycle** (§9, §10): create-or-resume keyed on ``sha256(logfile)`` —
  match reuses + resumes from ``last_phase_completed`` (G1 crash-resume for
  free), mismatch refuses without ``--force`` (G4), newer schema refuses
  (§8). One writer, ``WAL``.
* **The typed write/read surface** (§7): phase-owned writers
  (``insert_events`` bulk + post-insert indexes per §11, ``upsert_*``,
  ``store_finding`` with R2 ``priority_score``, ``add_kb_proposal`` — the C2
  LLM→KB path, ``audit`` with the G3 ``session_id``) and the agent-doc seed
  reads (``top_error_templates``, ``first_warning_per_stage``,
  ``stages_missing_completion``, ``unknown_message_ids``).
* **A drop-in for ``analysis.memory.EpisodicMemory``** — the SQLite backing
  ``memory.py`` promised. The Analysis layer's "event id" convention is the
  1-indexed ``line_no`` (its reference impl, §4.2 step 5, §8.1); this DAO
  honours that exactly so the existing analysis suite/report run unchanged
  on a real DB. The ``events.event_id`` PK (monotonic ingestion order, what
  ``findings`` reference per §4.6) is storage-internal bookkeeping; the two
  are kept distinct and never conflated.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import sqlite3
from datetime import datetime
from typing import Iterable

from ..analysis.memory import (EpisodicMemory, FileMeta, StageSummary,
                               UNKNOWN_STAGE)
from ..analysis.schema import FindingKind, Target
from ..clustering.template import NO_STAGE, Template
from ..enrichment.schema import Enrichment, EnrichmentStatus, SemanticCategory
from ..schema import Event, Severity
from . import migrations
from .config import StorageConfig
from .schema import (EPISODIC_DDL, EPISODIC_INDEXES, PHASE_NONE, PHASES,
                     SCHEMA_VERSION, KBProposal, Stage, StorageCollisionError,
                     StorageCorruptError, StorageError, StoredFinding,
                     next_phase, validate_kb_proposal, validate_stage,
                     validate_stored_finding)

_WARN_PLUS = {Severity.WARN, Severity.ERROR, Severity.FATAL}
_ERROR_SEVS = (Severity.ERROR.value, Severity.FATAL.value)
# String projection of _WARN_PLUS for SQL `IN` binds; derived (not re-listed)
# so it cannot drift from the set. sorted() keeps it deterministic.
_WARN_PLUS_SEVS = tuple(sorted(s.value for s in _WARN_PLUS))
_NO_RAW_SEVS = {Severity.INFO.value, Severity.DEBUG.value}


def sha256_file(path: str, _chunk: int = 1 << 20) -> str:
    """Streaming sha256 — the §9 linchpin. Never loads the file (the
    parser's bounded-memory ethos applies here too)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(_chunk), b""):
            h.update(blk)
    return h.hexdigest()


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class EpisodicDAO(EpisodicMemory):
    """SQLite-backed episodic store. Build via :meth:`open_or_create`; the
    constructor is for an already-decided connection only."""

    def __init__(self, conn: sqlite3.Connection, logfile_path: str,
                 config: StorageConfig) -> None:
        self._c = conn
        self.logfile_path = logfile_path
        self.config = config
        self._line_index: list[int] | None = None   # lazy, for stage_at_line

    # --- §9 / §10 lifecycle -------------------------------------------

    @classmethod
    def open_or_create(cls, logfile_path: str,
                       config: StorageConfig | None = None,
                       force: bool = False) -> "EpisodicDAO":
        """The §9 decision table:

        2. no DB              → create, write ``meta``, resume at ``parse``.
        3. DB, sha256 matches → reuse, resume at ``next(last_phase)`` (G1).
        4. DB, sha256 differs → refuse (``StorageCollisionError``) unless
           ``force``.
        5. ``force``          → discard + recreate.
        """
        cfg = config or StorageConfig()
        src = os.path.abspath(logfile_path)
        db_path = StorageConfig.episodic_db_path(src)
        digest = sha256_file(src)
        size = os.path.getsize(src)

        if force and os.path.exists(db_path):
            os.remove(db_path)
            for sfx in ("-wal", "-shm"):                # WAL sidecars
                if os.path.exists(db_path + sfx):
                    os.remove(db_path + sfx)

        if not os.path.exists(db_path):
            return cls._create(db_path, src, digest, size, cfg)

        try:
            conn = cls._connect(db_path, cfg)
            dao = cls(conn, src, cfg)
            stored = dao._meta_get("logfile_sha256")
        except sqlite3.DatabaseError as e:                  # §12 corrupt DB
            raise StorageCorruptError(
                f"{db_path} unreadable (table 'meta'): {e!r}; use --force "
                f"to recreate (data is not auto-deleted)") from e
        if stored != digest:                                # §9.4 (G4)
            conn.close()
            raise StorageCollisionError(
                f"{db_path} is a stale DB from a different log "
                f"(sha256 mismatch). Pass --force to overwrite, or choose a "
                f"different output path; logbuster will not mix two logs.")
        db_v = migrations.read_version(conn)                # §8
        new_v = migrations.apply(conn, db_v, SCHEMA_VERSION)
        if new_v != db_v:
            dao.audit("schema_migrated", {"from": db_v, "to": new_v})
        dao.audit("db_resumed", {"resume_phase": dao.resume_phase})
        return dao

    @classmethod
    def _connect(cls, db_path: str, cfg: StorageConfig) -> sqlite3.Connection:
        conn = sqlite3.connect(db_path)
        conn.execute(f"PRAGMA journal_mode={cfg.journal_mode}")
        return conn

    @classmethod
    def _create(cls, db_path: str, src: str, digest: str, size: int,
                cfg: StorageConfig) -> "EpisodicDAO":
        cls._preflight_writable(db_path)                    # §12 fail early
        conn = cls._connect(db_path, cfg)
        try:
            with conn:
                conn.executescript(EPISODIC_DDL)            # indexes deferred
            dao = cls(conn, src, cfg)
            now = datetime.now().isoformat()
            dao._meta_set_many({
                "schema_version": str(SCHEMA_VERSION),
                "logfile_path": src,
                "logfile_sha256": digest,
                "logfile_size_bytes": str(size),
                "created_at": now,
                "last_phase_completed": PHASE_NONE,
                "tool": "",
                "tool_version": "",
                "analyzer_version": "",
                "model_name": "",
                "prompt_versions_json": "{}",
            })
            dao.audit("db_created", {"sha256": digest, "size": size})
            return dao
        except sqlite3.Error as e:                          # principle 6
            conn.close()
            raise StorageError(f"failed to create {db_path}: {e!r}") from e

    @staticmethod
    def _preflight_writable(db_path: str) -> None:
        """§12 row 1: disk full / unwritable is fatal — fail *before*
        parsing starts, not 50M rows in."""
        d = os.path.dirname(db_path) or "."
        try:
            os.makedirs(d, exist_ok=True)
            probe = db_path + ".probe"
            with open(probe, "w") as fh:
                fh.write("ok")
            os.remove(probe)
        except OSError as e:
            raise StorageError(
                f"storage location not writable ({d}): {e!r}; aborting "
                f"before parse (principle 6)") from e

    # --- §8 / G1 phase tracking ---------------------------------------

    def schema_version(self) -> int:
        return int(self._meta_get("schema_version"))

    def last_phase_completed(self) -> str:
        return self._meta_get("last_phase_completed") or PHASE_NONE

    @property
    def resume_phase(self) -> str | None:
        """The phase the pipeline should (re)start at, or ``None`` when this
        log is fully analyzed (G1)."""
        return next_phase(self.last_phase_completed())

    def should_run(self, phase: str) -> bool:
        """G1: skip phases already committed in a prior (crashed) run."""
        if phase not in PHASES:
            raise StorageError(f"unknown phase {phase!r}")
        done = self.last_phase_completed()
        if done == PHASE_NONE:
            return True
        return PHASES.index(phase) > PHASES.index(done)

    def mark_phase_completed(self, phase: str) -> None:
        """Commit a phase boundary (§10: each phase is one transaction). At
        ``parse`` end this also builds the deferred indexes (§11)."""
        if phase not in PHASES:
            raise StorageError(f"unknown phase {phase!r}")
        try:
            with self._c:
                if phase == "parse":
                    self._c.executescript(EPISODIC_INDEXES)
                self._c.execute(
                    "UPDATE meta SET value=? WHERE key='last_phase_completed'",
                    (phase,))
        except sqlite3.Error as e:                          # principle 6
            raise StorageError(
                f"failed to commit phase {phase}: {e!r}") from e
        self.audit("phase_completed", {"phase": phase})

    # --- §7 writers (phase-owned) -------------------------------------

    def insert_events(self, events: Iterable[Event]) -> int:
        """Parser-phase bulk write. ``executemany`` in batches of
        ``bulk_insert_batch`` (§11, target ≥100k/sec). ``event_id`` is
        assigned monotonically here == ingestion order (the §4.2 stable
        handle ``findings`` reference). ``raw_text`` honours the §11
        ``store_raw_text`` policy. Indexes are built later, at
        ``mark_phase_completed('parse')`` — never during the insert.

        §12 "resume parse from scratch": the parser streams the whole event
        iterator in one call, so entering ``insert_events`` clears any rows
        from a prior *crashed* parse (parse never committed → its rows are
        not a boundary). This makes the phase idempotent (principle 4) — a
        resumed parse cannot duplicate ``line_no``s under a new
        ``event_id``."""
        try:
            with self._c:
                self._c.execute("DELETE FROM events")
        except sqlite3.Error as e:
            raise StorageError(f"insert_events reset failed: {e!r}") from e
        sql = ("INSERT INTO events (event_id, line_no, line_start, line_end, "
               "raw_text, tool, tool_version, parser_name, parser_confidence,"
               " timestamp, severity, severity_raw, message_id, stage, "
               "command_context, body, template_id, template_str, tags_json) "
               "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
        policy = self.config.store_raw_text
        batch: list[tuple] = []
        n = 0
        nxt = self._next_event_id()
        try:
            for ev in events:
                sev = ev.severity.value
                if policy == "never":
                    raw = None
                elif policy == "non_info_only" and sev in _NO_RAW_SEVS:
                    raw = None
                else:
                    raw = ev.raw_text
                batch.append((
                    nxt, ev.line_no, ev.line_span[0], ev.line_span[1], raw,
                    ev.tool, ev.tool_version, ev.parser_name,
                    ev.parser_confidence, _iso(ev.timestamp), sev,
                    ev.severity_raw, ev.message_id, ev.stage,
                    ev.command_context, ev.body, ev.template_id,
                    ev.template_str, json.dumps(sorted(ev.tags)),
                ))
                nxt += 1
                n += 1
                if len(batch) >= self.config.bulk_insert_batch:
                    self._executemany_commit(sql, batch)
                    batch.clear()
            if batch:
                self._executemany_commit(sql, batch)
        except sqlite3.Error as e:                          # principle 6
            raise StorageError(f"insert_events failed: {e!r}") from e
        self._line_index = None
        return n

    def upsert_templates(self, templates: Iterable[Template]) -> None:
        """Clustering-phase write. Idempotent (``INSERT OR REPLACE`` on the
        ``template_id`` natural key — principle 4: re-running a phase does
        not duplicate rows)."""
        sql = ("INSERT OR REPLACE INTO templates VALUES "
               "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
        rows = [(
            t.template_id, t.tool, t.template_str, t.drain3_cluster_id,
            t.event_count, t.first_line, t.last_line,
            json.dumps(t.severity_distribution),
            json.dumps(t.stage_distribution),
            json.dumps(t.message_id_distribution),
            _iso(t.first_seen), _iso(t.last_seen), t.time_span_seconds,
            int(t.is_error_template), int(t.is_warning_template),
            int(t.is_high_volume), int(t.spans_multiple_stages),
        ) for t in templates]
        self._executemany_commit(sql, rows)

    def upsert_enrichment(self, e: Enrichment) -> None:
        """Enrichment-phase write. One row per template (the §3 enrichment
        invariant: skipped/failed are *rows*, not absences — the PK enforces
        it)."""
        cat = (e.semantic_category.value
               if isinstance(e.semantic_category, SemanticCategory) else None)
        rci = (None if e.is_root_cause_indicator is None
               else int(e.is_root_cause_indicator))
        self._execute_commit(
            "INSERT OR REPLACE INTO enrichments VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (e.template_id, e.status.value, e.confirmed_severity, cat,
             e.description, rci, e.model_name, e.prompt_version,
             _iso(e.enriched_at) or datetime.now().isoformat(),
             int(e.cache_hit), e.failure_reason))

    def upsert_stages(self, stages: Iterable[Stage]) -> None:
        """Clustering-finalize write (AUDIT G5). The rollup Analysis §4.2
        reads; ``first_warning_per_stage`` / ``stages_missing_completion``
        are answered from here."""
        rows = []
        for s in stages:
            validate_stage(s)
            rows.append((
                s.stage_id, s.stage_name, s.sequence_index, s.start_line,
                s.end_line, int(s.completed), s.event_count, s.error_count,
                s.warn_count, s.first_warn_event_id, s.first_error_event_id))
        self._executemany_commit(
            "INSERT OR REPLACE INTO stages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            rows)

    def store_finding(self, f, *, priority_score: float,
                       primary_event_id: int | None = None,
                       primary_template_id: int | None = None,
                       created_by: str = "rca_pipeline",
                       prompt_hash: str = "",
                       session_id: str | None = None) -> None:
        """Analysis-phase write. Accepts an ``analysis.Finding`` (mapped to
        the §4.6 projection plus the agent-doc-only fields R2
        ``priority_score`` / ``created_by`` / G2 ``prompt_hash``) or a
        ready ``StoredFinding``. The §4.6 evidence invariant
        (``primary_event_id`` *or* ``primary_template_id``) is enforced at
        this boundary — a SQLite ``CHECK`` cannot express the OR cleanly."""
        sf = f if isinstance(f, StoredFinding) else _finding_to_row(
            f, priority_score, primary_event_id, primary_template_id,
            created_by, prompt_hash)
        validate_stored_finding(sf)                         # tripwire
        self._execute_commit(
            "INSERT OR REPLACE INTO findings (finding_id, kind, title, "
            "summary, primary_event_id, primary_template_id, "
            "related_event_ids, related_template_ids, stage, line_start, "
            "line_end, hypothesis, suggested_actions, alternatives, "
            "kb_references, confidence, priority_score, created_at, "
            "created_by, triggered_by_finding_id, llm_model, prompt_hash, "
            "prompt_version, status, user_notes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sf.finding_id, sf.kind, sf.title, sf.summary,
             sf.primary_event_id, sf.primary_template_id,
             json.dumps(sf.related_event_ids),
             json.dumps(sf.related_template_ids), sf.stage, sf.line_start,
             sf.line_end, sf.hypothesis, json.dumps(sf.suggested_actions),
             json.dumps(sf.alternatives), json.dumps(sf.kb_references),
             sf.confidence, sf.priority_score, _iso(sf.created_at),
             sf.created_by, sf.triggered_by_finding_id, sf.llm_model,
             sf.prompt_hash, sf.prompt_version, sf.status, sf.user_notes))
        self.audit("finding_stored",
                   {"finding_id": sf.finding_id,
                    "priority_score": sf.priority_score}, session_id)

    def add_kb_proposal(self, p: KBProposal) -> int:
        """The C2 path: the *only* sanctioned LLM→semantic route, and it is
        gated — this writes a review queue in episodic memory, never
        ``knowledge.db``. Returns the assigned ``proposal_id``."""
        validate_kb_proposal(p)
        created = _iso(p.created_at) or datetime.now().isoformat()
        try:
            with self._c:
                cur = self._c.execute(
                    "INSERT INTO kb_proposals (message_id, tool, "
                    "proposed_meaning, proposed_causes, proposed_fix, "
                    "source_finding_id, llm_model, created_at, review_status)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (p.message_id, p.tool, p.proposed_meaning,
                     json.dumps(p.proposed_causes), p.proposed_fix,
                     p.source_finding_id, p.llm_model, created,
                     p.review_status))
                pid = int(cur.lastrowid)
        except sqlite3.Error as e:
            raise StorageError(f"add_kb_proposal failed: {e!r}") from e
        self.audit("kb_proposal_added",
                   {"proposal_id": pid, "message_id": p.message_id})
        return pid

    def audit(self, event_type: str, payload: dict,
              session_id: str | None = None) -> None:
        """The §4.8 audit trail. ``session_id`` resolves G3: ``NULL`` for
        batch mode, the chat session id for a chat turn — so ``logagent
        audit`` can filter batch vs a specific session. Best-effort: an
        audit-write failure must not abort the run it is only observing."""
        try:
            with self._c:
                self._c.execute(
                    "INSERT INTO audit_log (ts, session_id, event_type, "
                    "payload) VALUES (?,?,?,?)",
                    (datetime.now().isoformat(), session_id, event_type,
                     json.dumps(payload, default=str)))
        except sqlite3.Error:
            pass

    # --- v2 / orchestration §7.1: the continue queue ------------------

    def save_pending_targets(self, targets: Iterable[Target],
                             session_id: str | None = None) -> int:
        """Snapshot the agent's *remaining* analyze queue at analyze-phase
        end (orchestration §7.1). Replaces the prior snapshot wholesale — the
        queue is one point-in-time set, not an append log — preserving order
        via the autoincrement ``seq``. Idempotent: re-saving the same queue
        yields the same load order (principle 4). Returns the count saved."""
        rows = []
        now = datetime.now().isoformat()
        for t in targets:
            kind = t.kind.value if isinstance(t.kind, FindingKind) else t.kind
            rows.append((kind, t.primary_event_id, t.primary_template_id,
                         t.stage, t.line_no, t.message_id,
                         t.triggered_by_finding_id, now))
        try:
            with self._c:
                self._c.execute("DELETE FROM pending_targets")
                if rows:
                    self._c.executemany(
                        "INSERT INTO pending_targets (kind, primary_event_id,"
                        " primary_template_id, stage, line_no, message_id, "
                        "triggered_by_finding_id, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?)", rows)
        except sqlite3.Error as e:                          # principle 6
            raise StorageError(
                f"save_pending_targets failed: {e!r}") from e
        self.audit("pending_targets_saved", {"count": len(rows)},
                   session_id)
        return len(rows)

    def load_pending_targets(self,
                             session_id: str | None = None) -> list[Target]:
        """Rehydrate the saved queue in its original order so ``continue``
        runs exactly the analyze work the budget-exhausted run skipped."""
        rows = self._c.execute(
            "SELECT kind, primary_event_id, primary_template_id, stage, "
            "line_no, message_id, triggered_by_finding_id "
            "FROM pending_targets ORDER BY seq").fetchall()
        out = [Target(
            kind=FindingKind(r[0]), primary_event_id=r[1],
            primary_template_id=r[2], stage=r[3], line_no=r[4],
            message_id=r[5], triggered_by_finding_id=r[6]) for r in rows]
        self.audit("pending_targets_loaded", {"count": len(out)},
                   session_id)
        return out

    def clear_pending_targets(self,
                              session_id: str | None = None) -> None:
        """Drop the queue — the run finished within budget, or ``continue``
        consumed it. A cleared (or never-written) queue is the normal,
        non-error state (the same first-class-empty stance the KB takes)."""
        try:
            with self._c:
                self._c.execute("DELETE FROM pending_targets")
        except sqlite3.Error as e:                          # principle 6
            raise StorageError(
                f"clear_pending_targets failed: {e!r}") from e
        self.audit("pending_targets_cleared", {}, session_id)

    def has_pending_targets(self) -> bool:
        r = self._c.execute(
            "SELECT 1 FROM pending_targets LIMIT 1").fetchone()
        return r is not None

    # --- §7 agent-loop seed reads -------------------------------------

    def events_around(self, line_no: int, before: int,
                      after: int) -> list[Event]:
        rows = self._c.execute(
            "SELECT * FROM events WHERE line_no BETWEEN ? AND ? "
            "ORDER BY line_no", (line_no - before, line_no + after)
        ).fetchall()
        return [self._row_to_event(r) for r in rows]

    def all_templates(self) -> list[Template]:
        """Whole catalog, ``template_id`` order. The sibling of
        ``top_error_templates`` the Orchestration resume path and a
        ``RetrievalMemory`` drop-in need (storage owns the SQL; callers stay
        SQL-free — §2 principle 2)."""
        rows = self._c.execute(
            "SELECT * FROM templates ORDER BY template_id").fetchall()
        return [self._row_to_template(r) for r in rows]

    def count_templates(self) -> int:
        r = self._c.execute("SELECT COUNT(*) FROM templates").fetchone()
        return int(r[0]) if r else 0

    def audit_tail(self, n: int = 40) -> list[str]:
        """The last ``n`` audit rows as ``"event_type: payload"`` strings,
        oldest→newest. The operator-facing read behind ``logagent`` ``--json``
        / status output; the audit *log* stays storage-owned."""
        rows = self._c.execute(
            "SELECT event_type, payload FROM audit_log "
            "ORDER BY audit_id DESC LIMIT ?", (max(0, n),)).fetchall()
        return [f"{et}: {pl}" for et, pl in rows][::-1]

    def top_error_templates(self, n: int) -> list[Template]:
        rows = self._c.execute(
            "SELECT * FROM templates WHERE is_error_template=1 "
            "ORDER BY event_count DESC LIMIT ?", (max(0, n),)).fetchall()
        return [self._row_to_template(r) for r in rows]

    def first_warning_per_stage(self) -> list[Event]:
        """G5: the classic smoking gun per stage. Reads the ``stages``
        rollup's ``first_warn_event_id`` and resolves each to its event."""
        out: list[Event] = []
        for (eid,) in self._c.execute(
                "SELECT first_warn_event_id FROM stages "
                "WHERE first_warn_event_id IS NOT NULL "
                "ORDER BY sequence_index").fetchall():
            r = self._c.execute(
                "SELECT * FROM events WHERE event_id=?", (eid,)).fetchone()
            if r is not None:
                out.append(self._row_to_event(r))
        return out

    def first_severe_event_per_stage(self) -> list[Event]:
        """The events-derived smoking gun per stage — the causal seeder's
        signal when the ``stages`` rollup is unpopulated (orchestration leaves
        it empty by decision, so ``first_warning_per_stage`` returns nothing
        on a real run). For each distinct ``events.stage``, the earliest
        WARN/ERROR/FATAL event by ``line_no`` (``_WARN_PLUS`` — the same
        "severe enough to be the smoking gun" notion ``stage_summary`` uses);
        stages ordered by that first-failure line, a NULL stage bucketed last.
        Deterministic; at most one event per stage."""
        rows = self._c.execute(
            "SELECT stage, MIN(line_no) AS ml FROM events "
            "WHERE severity IN (?,?,?) GROUP BY stage "
            "ORDER BY (stage IS NULL), ml",
            _WARN_PLUS_SEVS).fetchall()
        out: list[Event] = []
        for _stage, ln in rows:
            r = self._c.execute(
                "SELECT * FROM events WHERE line_no=?", (ln,)).fetchone()
            if r is not None:
                out.append(self._row_to_event(r))
        return out

    def stages_missing_completion(self) -> list[Stage]:
        """G5: ``completed=0`` and ``end_line IS NULL`` — prime
        ``MISSING_COMPLETION`` seeds (agent doc §5.3)."""
        rows = self._c.execute(
            "SELECT * FROM stages WHERE completed=0 AND end_line IS NULL "
            "ORDER BY sequence_index").fetchall()
        return [self._row_to_stage(r) for r in rows]

    def unknown_message_ids(self, known: set[str]) -> list[str]:
        """Message ids present in the log but absent from the KB the caller
        passes (the agent loop already holds ``SemanticDAO``)."""
        rows = self._c.execute(
            "SELECT DISTINCT message_id FROM events "
            "WHERE message_id IS NOT NULL").fetchall()
        return sorted({m for (m,) in rows if m not in known})

    def findings(self, **filters) -> list[StoredFinding]:
        """Stored findings, optionally filtered. Only a fixed column
        whitelist is bindable — no SQL is built from caller strings."""
        allowed = {"kind", "confidence", "status", "prompt_hash",
                   "created_by", "triggered_by_finding_id"}
        clauses, params = [], []
        for k, v in filters.items():
            if k not in allowed:
                raise StorageError(f"findings(): unknown filter {k!r}")
            clauses.append(f"{k}=?")
            params.append(v)
        sql = "SELECT * FROM findings"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority_score DESC, finding_id"
        return [self._row_to_finding(r)
                for r in self._c.execute(sql, params).fetchall()]

    def kb_proposals(self, review_status: str | None = None
                      ) -> list[KBProposal]:
        """Consumed by ``kb review`` (§13). Defaults to the pending queue."""
        if review_status is None:
            rows = self._c.execute(
                "SELECT * FROM kb_proposals ORDER BY proposal_id").fetchall()
        else:
            rows = self._c.execute(
                "SELECT * FROM kb_proposals WHERE review_status=? "
                "ORDER BY proposal_id", (review_status,)).fetchall()
        return [self._row_to_proposal(r) for r in rows]

    # --- analysis.EpisodicMemory drop-in (id == line_no) --------------

    def get_event(self, event_id: int) -> Event | None:
        r = self._c.execute(
            "SELECT * FROM events WHERE line_no=?", (event_id,)).fetchone()
        return self._row_to_event(r) if r else None

    def get_template(self, template_id: int) -> Template | None:
        r = self._c.execute(
            "SELECT * FROM templates WHERE template_id=?",
            (template_id,)).fetchone()
        return self._row_to_template(r) if r else None

    def get_enrichment(self, template_id: int) -> Enrichment | None:
        r = self._c.execute(
            "SELECT * FROM enrichments WHERE template_id=?",
            (template_id,)).fetchone()
        return self._row_to_enrichment(r) if r else None

    def stage_at_line(self, line_no: int) -> str | None:
        r = self._c.execute(
            "SELECT stage_name FROM stages WHERE start_line<=? AND "
            "(end_line IS NULL OR end_line>=?) ORDER BY sequence_index DESC "
            "LIMIT 1", (line_no, line_no)).fetchone()
        if r is not None:
            return r[0]
        ev = self._c.execute(
            "SELECT stage FROM events WHERE line_no=?", (line_no,)).fetchone()
        if ev is not None:
            return ev[0]
        idx = self._lines()
        i = bisect.bisect_right(idx, line_no) - 1           # nearest prior
        if i >= 0:
            return self._c.execute(
                "SELECT stage FROM events WHERE line_no=?",
                (idx[i],)).fetchone()[0]
        return None

    def events_in_window(self, start_line: int,
                         end_line: int) -> list[Event]:
        rows = self._c.execute(
            "SELECT * FROM events WHERE line_no BETWEEN ? AND ? "
            "ORDER BY line_no", (start_line, end_line)).fetchall()
        return [self._row_to_event(r) for r in rows]

    def last_events(self, n: int) -> list[Event]:
        if n <= 0:
            return []
        rows = self._c.execute(
            "SELECT * FROM events ORDER BY line_no DESC LIMIT ?",
            (n,)).fetchall()
        return [self._row_to_event(r) for r in reversed(rows)]

    def stage_summary(self, stage: str) -> StageSummary:
        evs = self._stage_events(stage)
        summ = StageSummary(stage=stage, event_count=len(evs))
        sev: dict[str, int] = {}
        tids: set[int] = set()
        for e in evs:
            sev[e.severity.value] = sev.get(e.severity.value, 0) + 1
            if e.template_id is not None:
                tids.add(e.template_id)
            if summ.first_warning is None and e.severity in _WARN_PLUS:
                summ.first_warning = e
        summ.severity_counts = sev
        summ.template_count = len(tids)
        if evs:
            summ.start_line = evs[0].line_no
            summ.end_line = evs[-1].line_span[1]
        srow = self._c.execute(
            "SELECT start_line, end_line, completed FROM stages "
            "WHERE stage_name=?", (stage,)).fetchone()
        if srow is not None:
            summ.start_line = srow[0] if srow[0] is not None else summ.start_line
            summ.end_line = srow[1] if srow[1] is not None else summ.end_line
            summ.completed = bool(srow[2])
        return summ

    def templates_in_stage(self, stage: str) -> list[Template]:
        key = NO_STAGE if stage in (UNKNOWN_STAGE, NO_STAGE) else stage
        rows = self._c.execute(
            "SELECT * FROM templates ORDER BY template_id").fetchall()
        out = [self._row_to_template(r) for r in rows]
        return [t for t in out if key in t.stage_distribution]

    def file_meta(self) -> FileMeta:
        srows = self._c.execute(
            "SELECT stage_name, completed FROM stages "
            "ORDER BY sequence_index").fetchall()
        detected = [s for s, _ in srows]
        if not detected:
            detected = [
                s for (s,) in self._c.execute(
                    "SELECT DISTINCT stage FROM events "
                    "WHERE stage IS NOT NULL").fetchall()]
        completed = [s for s, c in srows if c]
        missing = [s for s, c in srows if not c]
        return FileMeta(
            file_path=self._meta_get("logfile_path") or self.logfile_path,
            tool=self._meta_get("tool") or "",
            tool_version=self._meta_get("tool_version") or None,
            analyzed_at=_dt(self._meta_get("created_at")),
            stages_detected=detected, stages_completed=completed,
            stages_missing_completion=missing,
            total_lines=self.total_lines())

    def total_lines(self) -> int:
        r = self._c.execute("SELECT MAX(line_end) FROM events").fetchone()
        return int(r[0]) if r and r[0] is not None else 0

    def message_ids_present(self) -> set[str]:
        ids = {m for (m,) in self._c.execute(
            "SELECT DISTINCT message_id FROM events "
            "WHERE message_id IS NOT NULL").fetchall()}
        for (blob,) in self._c.execute(
                "SELECT message_id_distribution FROM templates").fetchall():
            try:
                ids.update(json.loads(blob))
            except (ValueError, TypeError):
                pass
        return ids

    # --- raw_text reconstruction (§11) --------------------------------

    def raw_text_for(self, event_id: int) -> str | None:
        """§11: when the ``store_raw_text`` policy dropped an event's
        ``raw_text``, recover it from the file by ``line_no``. Safe within a
        run — the sha256 in ``meta`` was verified on open, so the file still
        is this log. Returns ``None`` if the file is gone."""
        r = self._c.execute(
            "SELECT line_start, line_end, raw_text FROM events "
            "WHERE event_id=?", (event_id,)).fetchone()
        if r is None:
            return None
        if r[2] is not None:
            return r[2]
        lo, hi = r[0], r[1]
        try:
            with open(self.logfile_path, "r", errors="replace") as fh:
                got = [ln.rstrip("\n").rstrip("\r")
                       for i, ln in enumerate(fh, 1) if lo <= i <= hi]
        except OSError:
            return None
        return "\n".join(got)

    # --- close --------------------------------------------------------

    def close(self) -> None:
        try:
            self._c.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "EpisodicDAO":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- internals ----------------------------------------------------

    def _stage_events(self, stage: str) -> list[Event]:
        if stage in (UNKNOWN_STAGE, NO_STAGE):
            rows = self._c.execute(
                "SELECT * FROM events WHERE stage IS NULL ORDER BY line_no"
            ).fetchall()
        else:
            rows = self._c.execute(
                "SELECT * FROM events WHERE stage=? ORDER BY line_no",
                (stage,)).fetchall()
        return [self._row_to_event(r) for r in rows]

    def _lines(self) -> list[int]:
        if self._line_index is None:
            self._line_index = [
                ln for (ln,) in self._c.execute(
                    "SELECT line_no FROM events ORDER BY line_no").fetchall()]
        return self._line_index

    def _next_event_id(self) -> int:
        r = self._c.execute("SELECT MAX(event_id) FROM events").fetchone()
        return (int(r[0]) + 1) if r and r[0] is not None else 1

    def _meta_get(self, key: str) -> str | None:
        r = self._c.execute(
            "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def _meta_set_many(self, kv: dict[str, str]) -> None:
        try:
            with self._c:
                self._c.executemany(
                    "INSERT OR REPLACE INTO meta VALUES (?,?)",
                    list(kv.items()))
        except sqlite3.Error as e:
            raise StorageError(f"meta write failed: {e!r}") from e

    def get_meta(self, key: str) -> str | None:
        """Public read of a ``meta`` row (the public face of ``_meta_get``)
        so callers never touch the connection — the orchestration preflight
        reads ``logfile_sha256`` through this for the §7.5 mid-run check."""
        return self._meta_get(key)

    def set_meta(self, key: str, value: str) -> None:
        """Update a ``meta`` row (e.g. parser fills ``tool`` after detection;
        analysis fills ``model_name``). Still the only door — no raw SQL
        outside storage."""
        self._meta_set_many({key: value})

    def _execute_commit(self, sql: str, params: tuple) -> None:
        try:
            with self._c:
                self._c.execute(sql, params)
        except sqlite3.Error as e:
            raise StorageError(f"write failed: {e!r}") from e

    def _executemany_commit(self, sql: str, rows: list[tuple]) -> None:
        try:
            with self._c:
                self._c.executemany(sql, rows)
        except sqlite3.Error as e:
            raise StorageError(f"bulk write failed: {e!r}") from e

    # --- row -> dataclass (the only place SQLite shape leaks back) -----

    @staticmethod
    def _row_to_event(r: sqlite3.Row | tuple) -> Event:
        # Column order is the §4.2 DDL order.
        ev = Event(
            line_no=r[1], line_span=(r[2], r[3]),
            raw_text=r[4] if r[4] is not None else r[15],   # body fallback
            tool=r[5], tool_version=r[6], parser_name=r[7],
            parser_confidence=r[8], timestamp=_dt(r[9]),
            severity=Severity(r[10]), severity_raw=r[11], message_id=r[12],
            stage=r[13], command_context=r[14], body=r[15],
            template_id=r[16], template_str=r[17])
        ev.tags = set(json.loads(r[18]) if r[18] else [])
        return ev

    @staticmethod
    def _row_to_template(r) -> Template:
        t = Template(template_id=r[0], tool=r[1], template_str=r[2])
        t.drain3_cluster_id = r[3]
        t.event_count = r[4]
        t.first_line, t.last_line = r[5], r[6]
        t.severity_distribution = json.loads(r[7])
        t.stage_distribution = json.loads(r[8])
        t.message_id_distribution = json.loads(r[9])
        t.first_seen, t.last_seen = _dt(r[10]), _dt(r[11])
        t.time_span_seconds = r[12]
        t.is_error_template = bool(r[13])
        t.is_warning_template = bool(r[14])
        t.is_high_volume = bool(r[15])
        t.spans_multiple_stages = bool(r[16])
        return t

    @staticmethod
    def _row_to_enrichment(r) -> Enrichment:
        cat = SemanticCategory(r[3]) if r[3] is not None else None
        rci = None if r[5] is None else bool(r[5])
        return Enrichment(
            template_id=r[0], status=EnrichmentStatus(r[1]),
            confirmed_severity=r[2], semantic_category=cat,
            description=r[4], is_root_cause_indicator=rci,
            model_name=r[6], prompt_version=r[7], enriched_at=_dt(r[8]),
            cache_hit=bool(r[9]), failure_reason=r[10])

    @staticmethod
    def _row_to_stage(r) -> Stage:
        return Stage(
            stage_id=r[0], stage_name=r[1], sequence_index=r[2],
            start_line=r[3], end_line=r[4], completed=bool(r[5]),
            event_count=r[6], error_count=r[7], warn_count=r[8],
            first_warn_event_id=r[9], first_error_event_id=r[10])

    @staticmethod
    def _row_to_finding(r) -> StoredFinding:
        return StoredFinding(
            finding_id=r[0], kind=r[1], title=r[2], summary=r[3],
            primary_event_id=r[4], primary_template_id=r[5],
            related_event_ids=json.loads(r[6]),
            related_template_ids=json.loads(r[7]),
            stage=r[8], line_start=r[9], line_end=r[10], hypothesis=r[11],
            suggested_actions=json.loads(r[12]),
            alternatives=json.loads(r[13]), kb_references=json.loads(r[14]),
            confidence=r[15], priority_score=r[16],
            created_at=_dt(r[17]), created_by=r[18],
            triggered_by_finding_id=r[19], llm_model=r[20],
            prompt_hash=r[21], prompt_version=r[22], status=r[23],
            user_notes=r[24])

    @staticmethod
    def _row_to_proposal(r) -> KBProposal:
        return KBProposal(
            proposal_id=r[0], message_id=r[1], tool=r[2],
            proposed_meaning=r[3], proposed_causes=json.loads(r[4]),
            proposed_fix=r[5], source_finding_id=r[6], llm_model=r[7],
            created_at=_dt(r[8]), review_status=r[9])


def _finding_to_row(f, priority_score: float,
                    primary_event_id: int | None,
                    primary_template_id: int | None,
                    created_by: str, prompt_hash: str) -> StoredFinding:
    """Map an ``analysis.Finding`` (§4.6: "mirrors the Finding dataclass plus
    priority_score"). The ``Finding`` carries no ``primary_*`` (those live on
    the agent's ``Target``), so the caller supplies them; absent that, fall
    back to the first related id/evidence line so the §4.6 evidence invariant
    still holds (``validate_stored_finding`` is the hard tripwire)."""
    pe = primary_event_id
    pt = primary_template_id
    if pe is None and pt is None:
        if f.related_template_ids:
            pt = f.related_template_ids[0]
        elif f.related_event_ids:
            pe = f.related_event_ids[0]
        elif f.evidence_event_lines:
            pe = f.evidence_event_lines[0]
    lr = f.line_range
    return StoredFinding(
        finding_id=f.finding_id, kind=f.kind.value, title=f.title,
        summary=f.summary, hypothesis=f.hypothesis,
        confidence=f.confidence.value, priority_score=float(priority_score),
        created_at=f.created_at, created_by=created_by,
        llm_model=f.model_name, prompt_hash=prompt_hash,
        prompt_version=f.prompt_version, primary_event_id=pe,
        primary_template_id=pt, related_event_ids=list(f.related_event_ids),
        related_template_ids=list(f.related_template_ids),
        stage=f.stage, line_start=lr[0] if lr else None,
        line_end=lr[1] if lr else None,
        suggested_actions=list(f.suggested_actions),
        alternatives=[{"hypothesis": a.hypothesis, "reason": a.reason}
                      for a in f.alternatives],
        kb_references=list(f.kb_references),
        triggered_by_finding_id=f.triggered_by_finding_id)
