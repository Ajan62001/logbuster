# Log Agent — Storage Layer Design

**Status:** Draft v0.1
**Scope:** The Storage layer — concrete persistence for episodic, semantic, and procedural memory. SQLite schema (DDL), the DAO boundary, the file layout, DB lifecycle, and the audit-table contract.
**Absorbs from the design audit:** C1, C3 (parser_confidence column), R2 (priority_score column), G1 (sequential pipeline), G2 (finding caching), G4 (DB collision handling), G5 (stages table).
**Out of scope:** Vector index internals (Retrieval layer), the KB *content* model (Knowledge Base doc), how layers *use* the data (their own docs).
**Goal:** Make every preceding doc concrete by giving it real tables and a real access contract.

---

## 1. What This Layer Does

Storage owns all durable state. It provides:

1. **Episodic store** — one SQLite DB per analyzed log file (`<logfile>.db`). Events, templates, enrichments, stages, findings, audit log.
2. **Semantic store** — a shared SQLite DB (`~/.logagent/knowledge.db`) plus the version-controlled `knowledge/` source files it's built from.
3. **Procedural store** — files under `~/.logagent/` (Drain3 trees, enrichment cache, finding cache).

Every other layer reaches storage **only through a typed DAO**. No layer issues raw SQL. This is the single most important rule in the doc: it lets the schema evolve behind a stable interface.

---

## 2. Design Principles

1. **One DB per log, plus shared stores.** Episodic memory is per-file and disposable. Semantic and procedural memory are shared and durable.
2. **DAO is the only door.** Raw SQL lives in the storage layer exclusively. Everything else calls typed methods.
3. **Schema is versioned.** A `meta` table records `schema_version`. Migrations are explicit and forward-only.
4. **Writes are idempotent where possible.** Re-running a phase should not duplicate rows. Natural keys and `INSERT OR REPLACE` used deliberately.
5. **The DB is the source of truth for a run.** The report is a rendering; the DB is the data. You can always re-render from the DB.
6. **Fail loud on storage errors.** Per the agent doc: non-fatal LLM/parse failures degrade quality, but a failed DB write is fatal and bubbles up.
7. **Sequential pipeline (G1).** v1 runs phases strictly in order: parse → cluster → enrich → analyze. Each phase fully completes and commits before the next begins. No streaming across phases. The DB makes phase boundaries durable so a crash can resume from the last completed phase.

---

## 3. File Layout

```
<working dir>/
  myrun.log                      # the input log (read-only to us)
  myrun.log.db                   # episodic memory for this log
  myrun.log.report.md            # rendered report (regenerable)

~/.logagent/
  knowledge.db                   # semantic memory (compiled from knowledge/)
  drain3/
    innovus.json                 # procedural: per-tool Drain3 tree
    generic.json
  enrichment_cache/
    qwen2.5-7b-instruct.sqlite   # procedural: per-model enrichment cache
  finding_cache/
    qwen2.5-7b-instruct.sqlite   # procedural: per-model finding cache
  sessions/
    <session_id>.json            # saved chat sessions (opt-in)

<project repo>/
  knowledge/                     # version-controlled KB source (YAML/MD)
    message_ids/*.yaml
    runbooks/*.md
```

Rationale: per-log artifacts sit next to the log so they're easy to find and delete. Shared state lives in `~/.logagent/`. KB *source* is in the repo (reviewable, version-controlled); the compiled `knowledge.db` is a build artifact.

---

## 4. Episodic Schema (`<logfile>.db`)

### 4.1 `meta`

```sql
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Rows: schema_version, logfile_path, logfile_sha256, logfile_size_bytes,
--       created_at, last_phase_completed, tool, tool_version,
--       analyzer_version, model_name, prompt_versions_json
```

`logfile_sha256` is the linchpin of DB-collision handling (§9). `last_phase_completed` is the linchpin of crash-resume (G1).

### 4.2 `events`

```sql
CREATE TABLE events (
    event_id           INTEGER PRIMARY KEY,   -- monotonic, == ingestion order
    line_no            INTEGER NOT NULL,
    line_start         INTEGER NOT NULL,
    line_end           INTEGER NOT NULL,
    raw_text           TEXT NOT NULL,
    tool               TEXT NOT NULL,
    tool_version       TEXT,
    parser_name        TEXT NOT NULL,
    parser_confidence  REAL NOT NULL,          -- AUDIT C3/decision 1: kept & used
    timestamp          TEXT,                   -- ISO8601 or NULL (A4: often NULL)
    severity           TEXT NOT NULL,          -- Severity enum incl. UNKNOWN
    severity_raw       TEXT,
    message_id         TEXT,
    stage              TEXT,
    command_context    TEXT,
    body               TEXT NOT NULL,
    template_id        INTEGER,                -- filled by clustering phase
    template_str       TEXT,
    tags_json          TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX idx_events_severity   ON events(severity);
CREATE INDEX idx_events_template   ON events(template_id);
CREATE INDEX idx_events_stage      ON events(stage);
CREATE INDEX idx_events_message_id ON events(message_id);
CREATE INDEX idx_events_line       ON events(line_no);
```

Notes:
- `event_id` is assigned by storage on insert, monotonic, equals ingestion order. This is the stable handle every other table references.
- `parser_confidence` is `NOT NULL` — the parser always sets it (1.0 for confident specific parses, ~0.5 generic). Decision 1: Analysis §6.1 reads it.
- `raw_text` may be large for multi-line events; acceptable. `truncate_body_chars` from the clustering doc bounds `body`, not `raw_text`.

### 4.3 `templates`

```sql
CREATE TABLE templates (
    template_id              INTEGER PRIMARY KEY,
    tool                     TEXT NOT NULL,
    template_str             TEXT NOT NULL,
    drain3_cluster_id        INTEGER NOT NULL,
    event_count              INTEGER NOT NULL,
    first_line               INTEGER NOT NULL,
    last_line                INTEGER NOT NULL,
    severity_distribution    TEXT NOT NULL,    -- JSON {sev: count}
    stage_distribution       TEXT NOT NULL,    -- JSON {stage: count}
    message_id_distribution  TEXT NOT NULL,    -- JSON {msgid: count}
    first_seen               TEXT,             -- ISO8601 or NULL
    last_seen                TEXT,
    time_span_seconds        REAL,
    is_error_template        INTEGER NOT NULL, -- 0/1
    is_warning_template      INTEGER NOT NULL,
    is_high_volume           INTEGER NOT NULL,
    spans_multiple_stages    INTEGER NOT NULL
);
CREATE INDEX idx_templates_tool        ON templates(tool);
CREATE INDEX idx_templates_high_volume ON templates(is_high_volume);
CREATE INDEX idx_templates_error       ON templates(is_error_template);
```

`template_id` global across tools within this DB (per clustering doc §3). Stable across runs only while the Drain3 tree persists — downstream must not assume universality.

### 4.4 `enrichments`

```sql
CREATE TABLE enrichments (
    template_id            INTEGER PRIMARY KEY REFERENCES templates(template_id),
    status                 TEXT NOT NULL,      -- ok|skipped|failed|cached
    confirmed_severity     TEXT,               -- NULL unless ok/cached
    semantic_category      TEXT,
    description            TEXT,               -- <= 200 chars enforced pre-insert
    is_root_cause_indicator INTEGER,           -- 0/1/NULL
    model_name             TEXT NOT NULL,
    prompt_version         TEXT NOT NULL,
    enriched_at            TEXT NOT NULL,
    cache_hit              INTEGER NOT NULL,   -- 0/1
    failure_reason         TEXT
);
```

One row per template (enrichment doc §3 invariant: skipped/failed are *rows*, not absences). The PK on `template_id` enforces this.

### 4.5 `stages` (AUDIT G5 — new table)

Analysis §4.2 needs stage summaries. This table is populated at the end of the clustering phase (events carry `stage`; this is the rollup).

```sql
CREATE TABLE stages (
    stage_id            INTEGER PRIMARY KEY,
    stage_name          TEXT NOT NULL,
    sequence_index      INTEGER NOT NULL,      -- order stages appeared
    start_line          INTEGER,
    end_line            INTEGER,               -- NULL if stage never ended
    completed           INTEGER NOT NULL,      -- 0/1 (G5 + parser expected-completion)
    event_count         INTEGER NOT NULL,
    error_count         INTEGER NOT NULL,
    warn_count          INTEGER NOT NULL,
    first_warn_event_id INTEGER,               -- the classic "smoking gun"
    first_error_event_id INTEGER
);
CREATE INDEX idx_stages_name ON stages(stage_name);
```

`completed` combines two signals: the next stage starting (implying this one ended) and the parser's `expected_completion_markers`. A stage with `completed = 0` and `end_line IS NULL` is a prime `MISSING_COMPLETION` seed (agent doc §5.3).

### 4.6 `findings`

Mirrors the Finding dataclass (agent doc §3), plus `priority_score` (AUDIT R2 / decision 4).

```sql
CREATE TABLE findings (
    finding_id            TEXT PRIMARY KEY,    -- F-001, ...
    kind                  TEXT NOT NULL,
    title                 TEXT NOT NULL,
    summary               TEXT NOT NULL,
    primary_event_id      INTEGER REFERENCES events(event_id),
    primary_template_id   INTEGER REFERENCES templates(template_id),
    related_event_ids     TEXT NOT NULL DEFAULT '[]',  -- JSON int array
    related_template_ids  TEXT NOT NULL DEFAULT '[]',
    stage                 TEXT,
    line_start            INTEGER,
    line_end              INTEGER,
    hypothesis            TEXT NOT NULL,
    suggested_actions     TEXT NOT NULL,       -- JSON string array
    alternatives          TEXT NOT NULL DEFAULT '[]',  -- JSON [{hypothesis,reason}]
    kb_references         TEXT NOT NULL DEFAULT '[]',
    confidence            TEXT NOT NULL,       -- high|medium|low|unknown
    priority_score        REAL NOT NULL,       -- AUDIT R2: queue priority at investigation
    created_at            TEXT NOT NULL,
    created_by            TEXT NOT NULL,       -- rca_pipeline|chat|followup
    triggered_by_finding_id TEXT,
    llm_model             TEXT NOT NULL,
    prompt_hash           TEXT NOT NULL,       -- AUDIT G2: finding-cache key
    prompt_version        TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'open',  -- open|dismissed|confirmed
    user_notes            TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_findings_confidence ON findings(confidence);
CREATE INDEX idx_findings_kind       ON findings(kind);
CREATE INDEX idx_findings_prompt_hash ON findings(prompt_hash);
```

A CHECK constraint enforces the agent-doc invariant that every finding is anchored to evidence:

```sql
-- enforced at DAO level rather than CHECK (SQLite CHECK can't do OR across NULLs cleanly):
-- DAO.store_finding() asserts primary_event_id IS NOT NULL OR primary_template_id IS NOT NULL
```

### 4.7 `kb_proposals` (AUDIT C2 — resolves the contradiction)

The audit found nobody owned writing provisional KB entries. Resolution: the **Analysis layer writes proposals here**; the KB management commands consume them. This table lives in episodic memory (it's about *this run's* discoveries) but feeds the shared KB after human review.

```sql
CREATE TABLE kb_proposals (
    proposal_id       INTEGER PRIMARY KEY,
    message_id        TEXT,
    tool              TEXT NOT NULL,
    proposed_meaning  TEXT NOT NULL,
    proposed_causes   TEXT NOT NULL DEFAULT '[]',   -- JSON array
    proposed_fix      TEXT,
    source_finding_id TEXT REFERENCES findings(finding_id),
    llm_model         TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    review_status     TEXT NOT NULL DEFAULT 'pending'  -- pending|approved|rejected
);
```

This is the single sanctioned path from LLM output toward semantic memory, and it is gated: nothing here reaches `knowledge.db` without a human running `logagent kb review` and approving. Agent doc §2.3's "LLM cannot write directly to semantic memory" stays intact — proposals are not semantic memory, they're a review queue.

### 4.8 `audit_log`

```sql
CREATE TABLE audit_log (
    audit_id    INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    session_id  TEXT,                          -- AUDIT G3: NULL for batch, set for chat
    event_type  TEXT NOT NULL,                 -- the 11 types from agent doc §6
    payload     TEXT NOT NULL                  -- JSON
);
CREATE INDEX idx_audit_session ON audit_log(session_id);
CREATE INDEX idx_audit_type    ON audit_log(event_type);
```

`session_id` resolves audit gap G3: batch-mode rows have `session_id IS NULL`; each chat turn stamps its session so `logagent audit` can filter batch vs a specific chat session.

---

## 5. Semantic Schema (`~/.logagent/knowledge.db`)

Compiled from the version-controlled `knowledge/` source. Rebuilt by `logagent kb build`. The DB is a derived artifact; the YAML/MD files are the source of truth.

```sql
CREATE TABLE kb_message_ids (
    message_id     TEXT PRIMARY KEY,
    tool           TEXT NOT NULL,
    severity_hint  TEXT,
    meaning        TEXT NOT NULL,
    common_causes  TEXT NOT NULL DEFAULT '[]',  -- JSON array
    typical_fix    TEXT,
    provisional    INTEGER NOT NULL DEFAULT 0,  -- 1 = approved-from-proposal, watch
    source_file    TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE kb_runbooks (
    runbook_id   TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    category     TEXT,                          -- maps to SemanticCategory
    stage        TEXT,
    body_md      TEXT NOT NULL,
    source_file  TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX idx_runbooks_category ON kb_runbooks(category);
CREATE INDEX idx_runbooks_stage    ON kb_runbooks(stage);
```

Analysis §4.2 step 3 (KB excerpt gathering) maps directly: lookup by `message_id`, by `category`, by `stage`. The indexes above exist for exactly those three access paths.

---

## 6. Procedural Stores

Not all SQLite — chosen per use.

| Store | Format | Keyed by | Invalidation |
|---|---|---|---|
| Drain3 trees | Drain3 native JSON | tool | age (30d), mask-config hash, manual |
| Enrichment cache | SQLite, per model | sha256(template_str\|model\|prompt_ver\|tool) | prompt_version, model, manual |
| Finding cache (G2) | SQLite, per model | prompt_hash | 7-day TTL, prompt_version, model, `--force` |

### 6.1 Finding cache (resolves audit G2)

```sql
-- ~/.logagent/finding_cache/<model>.sqlite
CREATE TABLE finding_cache (
    prompt_hash   TEXT PRIMARY KEY,
    finding_json  TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
```

Decision: findings **are** cached. On re-analysis, if a target produces a prompt whose hash hits an unexpired entry (≤7 days, same `prompt_version`, same model), the cached finding is reused and an audit `finding_cache_hit` event is logged. `--force` bypasses. Rationale for the 7-day TTL (vs enrichment's no-expiry): finding *quality* improves as we iterate prompts during early development; stale findings are worse than stale classifications. Once `prompt_version` stabilizes, the TTL is effectively moot because the version pins it anyway.

---

## 7. The DAO Boundary

Every layer talks to storage through `EpisodicDAO`, `SemanticDAO`, `ProceduralDAO`. Representative surface (not exhaustive):

```python
class EpisodicDAO:
    # lifecycle
    def open_or_create(self, logfile_path: str) -> "EpisodicDAO"
    def schema_version(self) -> int
    def last_phase_completed(self) -> str          # G1 crash-resume
    def mark_phase_completed(self, phase: str) -> None

    # write (phase-owned)
    def insert_events(self, events: Iterable[Event]) -> None      # parser
    def upsert_templates(self, templates: Iterable[Template]) -> None  # clustering
    def upsert_enrichment(self, e: Enrichment) -> None            # enrichment
    def upsert_stages(self, stages: Iterable[Stage]) -> None      # clustering finalize
    def store_finding(self, f: Finding) -> None                   # analysis
    def add_kb_proposal(self, p: KBProposal) -> None              # analysis (C2)
    def audit(self, event_type: str, payload: dict,
              session_id: str | None = None) -> None              # all

    # read (everyone)
    def events_around(self, line_no: int, before: int, after: int) -> list[Event]
    def top_error_templates(self, n: int) -> list[Template]
    def first_warning_per_stage(self) -> list[Event]
    def stages_missing_completion(self) -> list[Stage]
    def unknown_message_ids(self, known: set[str]) -> list[str]
    def templates_in_stage(self, stage: str) -> list[Template]
    def findings(self, **filters) -> list[Finding]

class SemanticDAO:
    def lookup_message_id(self, mid: str) -> KBMessageID | None
    def runbooks_by_category(self, cat: str, limit: int) -> list[KBRunbook]
    def runbooks_by_stage(self, stage: str, limit: int) -> list[KBRunbook]

class ProceduralDAO:
    def load_drain3(self, tool: str) -> bytes | None
    def save_drain3(self, tool: str, blob: bytes) -> None
    def get_enrichment_cache(self, key: str) -> Enrichment | None
    def put_enrichment_cache(self, key: str, e: Enrichment) -> None
    def get_finding_cache(self, prompt_hash: str) -> Finding | None
    def put_finding_cache(self, prompt_hash: str, f: Finding) -> None
```

The seed queries the agent doc §5 needs (`top_error_templates`, `first_warning_per_stage`, `stages_missing_completion`, `unknown_message_ids`) are first-class DAO methods, not ad-hoc SQL in the agent loop. This keeps the agent loop readable and the SQL testable in isolation.

---

## 8. Schema Versioning & Migration

- `meta.schema_version` is an integer, starts at `1`.
- Migrations are forward-only Python functions `migrate_N_to_N+1(conn)`.
- On `open_or_create`, if the DB's version < code's version, migrations run in sequence inside a transaction; on any failure the transaction rolls back and the run aborts loudly (principle 6).
- If the DB's version > code's version (older binary, newer DB), refuse to open — never silently corrupt.

---

## 9. DB Lifecycle & Collision Handling (resolves audit G4)

When `logagent analyze myrun.log` runs:

1. Compute `sha256(myrun.log)`.
2. If `myrun.log.db` does not exist → create, write `meta`, proceed from phase `parse`.
3. If it exists and `meta.logfile_sha256` **matches** → same log, reuse. Resume from `last_phase_completed` (skip done phases; G1). This makes re-runs cheap and crash-resume automatic.
4. If it exists and `meta.logfile_sha256` **differs** → stale DB from a different log at the same path. **Refuse** and tell the user to pass `--force` (overwrite, fresh DB) or choose a different output path. Never silently mix two logs' data.
5. `--force` always discards and recreates the DB.

This single rule (hash in `meta`, compare on open) resolves G4 and gives crash-resume (G1) for free.

---

## 10. Concurrency & Integrity

- One writer per episodic DB. The tool is single-process per log in v1; no cross-process locking designed. SQLite `journal_mode=WAL` for reasonable read-during-write within the process.
- Each phase commits as a transaction (or batched transactions for large `insert_events`). A crash leaves the DB at the last committed phase boundary, which `last_phase_completed` records.
- Semantic `knowledge.db` is read-mostly; rebuilt wholesale by `kb build`, so no concurrent-write concern.
- Procedural caches are append/replace by key; last-write-wins is acceptable.

---

## 11. Sizing & Performance

- A multi-GB log with ~50M lines yields ~50M `events` rows. SQLite handles this but the DB will be large (tens of GB). Mitigations:
  - `raw_text` dominates size. Config option `store_raw_text = "always" | "non_info_only" | "never"` (default `non_info_only`): INFO/DEBUG events store `body` only, reconstructing context from the file by `line_no` when needed.
  - Bulk insert via `executemany` inside transactions of 10k rows. Target ≥ 100k event-inserts/sec.
- Indexes are created **after** bulk event insert completes (parser phase end), not before — index maintenance during 50M inserts is the classic SQLite slowdown.
- `templates`, `enrichments`, `findings`, `stages` are all small (thousands of rows at most); negligible.

---

## 12. Failure Modes

| Failure | Handling |
|---|---|
| DB file unwritable / disk full | Fatal. Abort loudly before parsing starts (pre-flight write check). |
| Schema migration fails | Roll back transaction, abort, leave DB at old version untouched. |
| `logfile_sha256` mismatch | Refuse, instruct `--force` (G4). Not a crash. |
| DB newer than code | Refuse to open. Not a crash. |
| Corrupt episodic DB | Report which table; offer `--force` to recreate. Do not auto-delete user data. |
| Corrupt procedural cache | Log warning, ignore that cache for the run, continue (it's regenerable). |
| Corrupt `knowledge.db` | Warn, run with empty semantic memory (Analysis §12 already handles "KB empty"). |
| Partial phase crash | `last_phase_completed` unchanged; next run resumes that phase from scratch (phases are idempotent via upserts). |

---

## 13. Interaction With Other Layers

| Layer | DAO methods used |
|---|---|
| Parser | `insert_events`, `audit`, `mark_phase_completed` |
| Clustering | `upsert_templates`, `upsert_stages`, `load/save_drain3`, `mark_phase_completed` |
| Enrichment | `upsert_enrichment`, enrichment-cache get/put, `audit` |
| Analysis | reads events/templates/enrichments/stages; `store_finding`, `add_kb_proposal`, finding-cache get/put, `audit` |
| Agent loop | the seed read-methods in §7; `audit` |
| Retrieval (future) | event/template reads + vector index (its own doc) |
| Interaction (future) | `findings`, `audit`, session files |
| KB mgmt (future) | reads `kb_proposals`, writes `knowledge/` source then `kb build` |

---

## 14. Open Questions

1. **Should `events` be partitionable per stage for very large logs?** Could speed stage-scoped queries. *Tentative:* no; indexes suffice at expected sizes. Revisit only if profiling shows stage queries are slow.
2. **Vector index: same DB file or sidecar?** Defer to Retrieval doc. Storage's only commitment: it will be a sidecar under the per-log artifacts, not inside `<logfile>.db`, so a corrupt index never risks episodic data.
3. **Retention/cleanup command?** `logagent clean` to delete `.db`/report for a log. *Tentative:* yes, v1, trivial.
4. **Compress `raw_text`?** Per-row zlib could cut DB size substantially. *Tentative:* defer; the `store_raw_text` policy in §11 is the simpler first lever.

---

## 15. Acceptance Criteria

The Storage layer is "done" for v1 when:

- [ ] All episodic tables (§4) created via versioned schema; `meta.schema_version` present.
- [ ] DAO classes implemented; **no raw SQL exists outside the storage module** (enforced by a grep test in CI).
- [ ] `parser_confidence` (decision 1) stored on every event; Analysis confidence rule reads it.
- [ ] `priority_score` (decision 4) stored on every finding.
- [ ] `stages` table (G5) populated at clustering-finalize; `first_warning_per_stage` / `stages_missing_completion` return correct results on a fixture.
- [ ] `kb_proposals` table (C2) is the only LLM→KB path; nothing writes `knowledge.db` except `kb build` from reviewed source.
- [ ] `audit_log.session_id` (G3) NULL for batch, set for chat-mode rows.
- [ ] DB-collision rule (G4): sha256 match reuses+resumes, mismatch refuses without `--force`.
- [ ] Crash-resume (G1): killing mid-enrich and re-running resumes from `enrich`, not `parse`.
- [ ] Bulk insert ≥ 100k events/sec; indexes built post-insert.
- [ ] All failure modes in §12 have passing tests.
- [ ] `store_raw_text` policy works for all three settings.
