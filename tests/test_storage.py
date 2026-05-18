"""Storage layer — storage_design.md §4-§15.

Same "fake the engine" stance as the rest of the suite: real SQLite (it is
stdlib), in-memory upstream products, no model. One test (or a tight
cluster) per §15 acceptance bullet and per §12 failure mode.
"""

import os
import re
import sqlite3
import time
from datetime import datetime, timedelta

import pytest

from logbuster.analysis import (AnalysisConfig, AnalysisLayer,
                                CallableLLMClient, Confidence, Finding,
                                FindingKind, Target)
from logbuster.clustering.template import Template
from logbuster.enrichment.schema import (Enrichment, EnrichmentStatus,
                                         SemanticCategory)
from logbuster.schema import Event, Severity
from logbuster.storage import (EpisodicDAO, ProceduralDAO, SemanticDAO,
                               StorageCollisionError, StorageConfig,
                               StorageCorruptError, StorageError,
                               StorageVersionError, build_knowledge_db,
                               next_phase)
from logbuster.storage import migrations
from logbuster.storage.schema import (KBProposal, SchemaError, Stage,
                                       StoredFinding, validate_stage,
                                       validate_stored_finding)


# --- builders --------------------------------------------------------

def _ev(line, sev=Severity.ERROR, *, tool="innovus", body="boom",
        stage="route", mid=None, tid=None, conf=1.0):
    return Event(
        line_no=line, line_span=(line, line), raw_text=f"raw {body}",
        tool=tool, tool_version="21.1", parser_name="InnovusParser",
        parser_confidence=conf, timestamp=datetime(2026, 5, 16, 1, line % 60),
        severity=sev, severity_raw=sev.value, message_id=mid, stage=stage,
        command_context="route_design", body=body, template_id=tid,
        template_str=body)


def _tmpl(tid, *, tool="innovus", err=True, stage="route", count=5):
    t = Template(template_id=tid, tool=tool, template_str="boom <NET>")
    t.drain3_cluster_id = tid % 1000
    t.event_count = count
    t.first_line, t.last_line = 1, 10
    t.severity_distribution = {"ERROR" if err else "INFO": count}
    t.stage_distribution = {stage: count}
    t.message_id_distribution = {"ENC-1": count}
    t.is_error_template = err
    return t


def _enr(tid, status=EnrichmentStatus.OK):
    if status in (EnrichmentStatus.OK, EnrichmentStatus.CACHED):
        return Enrichment(
            template_id=tid, status=status, confirmed_severity="ERROR",
            semantic_category=SemanticCategory.DRC_VIOLATION,
            description="drc", is_root_cause_indicator=True,
            model_name="qwen2.5:7b-instruct", prompt_version="v1",
            enriched_at=datetime.now(), cache_hit=False)
    return Enrichment(template_id=tid, status=status,
                      model_name="m", prompt_version="v1",
                      enriched_at=datetime.now(), cache_hit=False,
                      failure_reason="x" if status is
                      EnrichmentStatus.FAILED else None)


def _finding(fid="F-001", tid=7):
    return Finding(
        finding_id=fid, kind=FindingKind.FATAL_EVENT, prompt_version="v1",
        model_name="qwen2.5:7b-instruct", created_at=datetime.now(),
        title="t", summary="s", hypothesis="a real hypothesis here",
        suggested_actions=["do x"], confidence=Confidence.MEDIUM,
        self_confidence="medium", related_template_ids=[tid],
        stage="route", line_range=(1, 3))


def _log(tmp_path, text="ERROR something broke\n"):
    p = tmp_path / "run.log"
    p.write_text(text)
    return str(p)


def _dao(tmp_path, **cfgkw):
    return EpisodicDAO.open_or_create(_log(tmp_path),
                                      StorageConfig(**cfgkw))


# --- §15.1 schema created & versioned --------------------------------

def test_schema_created_and_versioned(tmp_path):
    d = _dao(tmp_path)
    tables = {r[0] for r in d._c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"meta", "events", "templates", "enrichments", "stages",
            "findings", "kb_proposals", "audit_log"} <= tables
    assert d.schema_version() == migrations.SCHEMA_VERSION == 2
    assert "pending_targets" in tables                  # v2 (orch §7.1)
    assert d.last_phase_completed() == "none"


# --- §15.2 DAO is the only door: no raw SQL outside storage ----------

def test_no_raw_sql_outside_storage_module():
    """§2 principle 2 / §15. The only sanctioned non-storage SQL is the
    pre-existing enrichment procedural cache (§6/§13 — ProceduralDAO
    delegates to it); a NEW leak anywhere else fails CI."""
    root = os.path.join(os.path.dirname(__file__), "..", "logbuster")
    pat = re.compile(r"sqlite3|CREATE TABLE|INSERT INTO|SELECT\s+.+\s+FROM")
    offenders = set()
    for dp, _, fns in os.walk(root):
        if os.path.sep + "storage" in dp:
            continue
        for fn in fns:
            if not fn.endswith(".py"):
                continue
            fp = os.path.join(dp, fn)
            if pat.search(open(fp, encoding="utf-8").read()):
                offenders.add(os.path.relpath(fp, root).replace(os.sep, "/"))
    assert offenders == {"enrichment/cache.py"}, offenders


# --- §15.3 parser_confidence stored on every event ------------------

def test_parser_confidence_stored(tmp_path):
    d = _dao(tmp_path)
    d.insert_events([_ev(1, conf=1.0), _ev(2, conf=0.5, tool="generic")])
    confs = [r[0] for r in d._c.execute(
        "SELECT parser_confidence FROM events ORDER BY line_no")]
    assert confs == [1.0, 0.5]
    assert d.get_event(2).parser_confidence == 0.5     # round-trips


# --- §15.4 priority_score stored on every finding -------------------

def test_priority_score_stored(tmp_path):
    d = _dao(tmp_path)
    d.upsert_templates([_tmpl(7)])
    d.store_finding(_finding(), priority_score=4.2, primary_template_id=7)
    (got,) = d._c.execute(
        "SELECT priority_score FROM findings WHERE finding_id='F-001'"
    ).fetchone()
    assert got == 4.2
    assert d.findings()[0].priority_score == 4.2


def test_store_finding_requires_evidence_anchor():
    f = _finding()
    f.related_template_ids = []
    f.related_event_ids = []
    f.evidence_event_lines = []
    with pytest.raises(SchemaError):
        validate_stored_finding(StoredFinding(
            finding_id="F-9", kind="x", title="t", summary="s",
            hypothesis="h", confidence="low", priority_score=1.0,
            created_at=datetime.now(), created_by="x", llm_model="m",
            prompt_hash="", prompt_version="v1"))


# --- §15.5 stages table (G5) + the two seed queries -----------------

def test_stage_g5_queries(tmp_path):
    d = _dao(tmp_path)
    d.insert_events([_ev(5, Severity.WARN, stage="place"),
                     _ev(9, Severity.ERROR, stage="place")])
    d.upsert_stages([
        Stage(stage_name="place", sequence_index=0, start_line=1,
              end_line=20, completed=True, event_count=2, error_count=1,
              warn_count=1, first_warn_event_id=1, first_error_event_id=2),
        Stage(stage_name="route", sequence_index=1, start_line=21,
              end_line=None, completed=False, event_count=0),
    ])
    fw = d.first_warning_per_stage()
    assert [e.line_no for e in fw] == [5]              # event_id 1 -> line 5
    miss = d.stages_missing_completion()
    assert [s.stage_name for s in miss] == ["route"]


def test_first_severe_event_per_stage(tmp_path):
    # The events-derived smoking gun: works with NO ``stages`` rollup (the
    # production reality the causal seeder depends on). Earliest WARN+ per
    # stage, stages by first-failure line, NULL stage bucketed last.
    d = _dao(tmp_path)
    d.insert_events([
        _ev(1, Severity.INFO, stage="place"),
        _ev(4, Severity.WARN, stage="place"),       # earliest severe @ place
        _ev(7, Severity.ERROR, stage="place"),
        _ev(9, Severity.ERROR, stage="route"),      # earliest severe @ route
        _ev(12, Severity.FATAL, stage="route"),
        _ev(2, Severity.INFO, stage="route"),
        _ev(15, Severity.ERROR, stage=None),        # NULL bucket → last
    ])
    out = d.first_severe_event_per_stage()
    assert [(e.stage, e.line_no) for e in out] == [
        ("place", 4), ("route", 9), (None, 15)]
    assert d.stages_missing_completion() == []      # rollup unpopulated


def test_upsert_stage_validation_tripwire(tmp_path):
    bad = Stage(stage_name="s", sequence_index=0, event_count=1,
                error_count=2)             # error+warn exceeds event_count
    with pytest.raises(SchemaError):
        validate_stage(bad)
    with pytest.raises(SchemaError):       # upsert_stages enforces it too
        _dao(tmp_path).upsert_stages([bad])


# --- §15.6 kb_proposals (C2) is the only LLM->KB path ---------------

def test_kb_proposal_is_the_only_llm_to_kb_path(tmp_path):
    d = _dao(tmp_path)
    pid = d.add_kb_proposal(KBProposal(
        tool="innovus", proposed_meaning="net not driven",
        message_id="ENC-9", proposed_causes=["missing buffer"],
        llm_model="qwen"))
    assert pid == 1
    props = d.kb_proposals("pending")
    assert props[0].message_id == "ENC-9"
    # SemanticDAO is read-only — there is no write/insert method at all.
    assert not any(m for m in dir(SemanticDAO)
                   if m.startswith(("insert", "add", "put", "write")))


# --- §15.7 audit_log.session_id (G3) --------------------------------

def test_audit_session_id_g3(tmp_path):
    d = _dao(tmp_path)
    d.audit("phase_started", {"p": "parse"})             # batch → NULL
    d.audit("chat_turn", {"q": "why?"}, session_id="S-1")  # chat → set
    rows = dict(d._c.execute(
        "SELECT event_type, session_id FROM audit_log").fetchall())
    assert rows["phase_started"] is None
    assert rows["chat_turn"] == "S-1"


# --- §15.8 DB-collision (G4) ----------------------------------------

def test_collision_refused_then_force(tmp_path):
    src = _log(tmp_path, "ERROR a\n")
    d = EpisodicDAO.open_or_create(src)
    d.insert_events([_ev(1)])
    d.close()
    # Same path, different content → sha256 mismatch → refuse.
    with open(src, "w") as fh:
        fh.write("ERROR totally different\n")
    with pytest.raises(StorageCollisionError):
        EpisodicDAO.open_or_create(src)
    # --force overwrites with a fresh DB.
    d2 = EpisodicDAO.open_or_create(src, force=True)
    assert d2._c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_match_reuses_same_db(tmp_path):
    src = _log(tmp_path)
    d = EpisodicDAO.open_or_create(src)
    d.insert_events([_ev(1)])
    d.mark_phase_completed("parse")
    d.close()
    d2 = EpisodicDAO.open_or_create(src)               # sha256 matches
    assert d2._c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    assert d2.last_phase_completed() == "parse"


# --- §15.9 crash-resume (G1) ----------------------------------------

def test_parse_phase_is_idempotent_after_crash(tmp_path):
    """§12 / principle 4: a parse that crashed before committing leaves
    uncommitted rows; resuming re-runs parse from scratch — no duplicate
    line_nos, and rebuilding the deferred indexes does not throw."""
    d = _dao(tmp_path)
    d.insert_events([_ev(1), _ev(2)])              # crashed before commit
    d.insert_events([_ev(1), _ev(2), _ev(3)])      # resumed from scratch
    rows = d._c.execute(
        "SELECT line_no FROM events ORDER BY line_no").fetchall()
    assert [r[0] for r in rows] == [1, 2, 3]       # no dupes
    d.mark_phase_completed("parse")
    d.mark_phase_completed("parse")                # IF NOT EXISTS → no throw


def test_crash_resume_from_enrich_not_parse(tmp_path):
    src = _log(tmp_path)
    d = EpisodicDAO.open_or_create(src)
    d.insert_events([_ev(1)])
    d.mark_phase_completed("parse")
    d.upsert_templates([_tmpl(7)])
    d.mark_phase_completed("cluster")
    d.close()                                          # "crash" mid-enrich
    d2 = EpisodicDAO.open_or_create(src)
    assert d2.resume_phase == "enrich"
    assert d2.should_run("enrich") and not d2.should_run("parse")
    assert next_phase("analyze") is None               # finished


# --- §15.10 bulk insert + deferred indexes (§11) --------------------

def test_indexes_built_after_parse_not_before(tmp_path):
    d = _dao(tmp_path)

    def idx_count():
        return d._c.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' "
            "AND name LIKE 'idx_%'").fetchone()[0]

    n = 5000
    t0 = time.perf_counter()
    d.insert_events(_ev(i) for i in range(1, n + 1))
    dt = time.perf_counter() - t0
    assert idx_count() == 0                             # §11: deferred
    d.mark_phase_completed("parse")
    assert idx_count() > 0                              # built at parse end
    assert n / dt > 50_000                              # generous floor


# --- §15.11 / §12 failure modes -------------------------------------

def test_preflight_unwritable_is_fatal():
    """§12 row 1: a non-writable storage location aborts loudly *before*
    parsing, not 50M rows in."""
    with pytest.raises(StorageError):
        EpisodicDAO._preflight_writable("/proc/cannot/write/here.db")


def test_db_newer_than_code_refused(tmp_path):
    src = _log(tmp_path)
    d = EpisodicDAO.open_or_create(src)
    d._c.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
    d._c.commit()
    d.close()
    with pytest.raises(StorageVersionError):
        EpisodicDAO.open_or_create(src)


def test_corrupt_episodic_db_reports_and_keeps_data(tmp_path):
    src = _log(tmp_path)
    db = StorageConfig.episodic_db_path(src)
    with open(db, "wb") as fh:
        fh.write(b"this is not a sqlite file at all")
    with pytest.raises(StorageCorruptError):
        EpisodicDAO.open_or_create(src)
    assert os.path.exists(db)                           # never auto-deleted


def test_corrupt_procedural_cache_degrades(tmp_path):
    cdir = tmp_path / "fc"
    cdir.mkdir()
    bad = cdir / "qwen2.5_7b-instruct.sqlite"
    bad.write_bytes(b"garbage not sqlite")
    from logbuster.storage.procedural import FindingCache
    fc = FindingCache(str(cdir), "qwen2.5:7b-instruct")
    assert fc.get("h", "v1") is None                    # no crash
    fc.put("h", _finding())                             # silently ignored
    assert any("disabled" in a for a in fc.audit)


def test_corrupt_knowledge_db_runs_empty(tmp_path):
    p = tmp_path / "knowledge.db"
    p.write_bytes(b"not a database")
    kb = SemanticDAO.open(db_path=str(p))
    assert kb.is_empty()
    assert kb.lookup("ENC-1") is None
    assert kb.known_message_ids() == set()


# --- §15.12 store_raw_text policy (all three) -----------------------

@pytest.mark.parametrize("policy,info_raw,err_raw", [
    ("always", "raw info", "raw boom"),
    ("non_info_only", None, "raw boom"),
    ("never", None, None),
])
def test_store_raw_text_policy(tmp_path, policy, info_raw, err_raw):
    d = _dao(tmp_path, store_raw_text=policy)
    d.insert_events([_ev(1, Severity.INFO, body="info"),
                     _ev(2, Severity.ERROR, body="boom")])
    raws = [r[0] for r in d._c.execute(
        "SELECT raw_text FROM events ORDER BY line_no")]
    assert raws == [info_raw, err_raw]
    # Dropped raw is recoverable from the file by line_no (§11).
    if policy == "never":
        d.logfile_path = _log(tmp_path)  # ensure file present
        # event_id 2 == ingestion order; reconstructs the matching line.
        assert d.raw_text_for(1) is not None


# --- migrations scaffold (§8) ---------------------------------------

def test_migration_noop_and_refuses_newer(tmp_path):
    src = _log(tmp_path)
    d = EpisodicDAO.open_or_create(src)
    assert migrations.apply(d._c, 2, 2) == 2            # equal → noop
    with pytest.raises(StorageVersionError):            # newer → refuse (§8)
        migrations.apply(d._c, 3, 2)


def test_migration_v1_to_v2_adds_pending_targets(tmp_path):
    """The first real migration (orch §7.1). Simulate a v1 DB (drop the
    table, stamp the version back), reconcile forward, assert the table is
    there and the version recorded — then assert idempotent re-apply."""
    src = _log(tmp_path)
    d = EpisodicDAO.open_or_create(src)
    d._c.execute("DROP TABLE pending_targets")
    d._c.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    d._c.commit()
    assert migrations.read_version(d._c) == 1
    assert migrations.apply(d._c, 1, 2) == 2
    tbls = {r[0] for r in d._c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "pending_targets" in tbls
    assert migrations.read_version(d._c) == 2
    # IF NOT EXISTS ⇒ re-running the migration on an already-v2 DB is safe.
    assert migrations.apply(d._c, 1, 2) == 2


# --- the central promise: DAOs are analysis drop-ins ----------------

def test_episodic_and_semantic_daos_drive_analysis_layer(tmp_path):
    """memory.py promised a SQLite DAO is a drop-in for the in-memory
    seams. Prove it: run the real AnalysisLayer against EpisodicDAO +
    SemanticDAO with a scripted LLM and get a stored, queryable finding —
    using the Analysis line_no event-id convention end to end."""
    src = _log(tmp_path, "L1\n" * 100)
    d = EpisodicDAO.open_or_create(src)
    events = ([_ev(10, Severity.INFO, body="starting place", stage="place")]
              + [_ev(50 + i, Severity.ERROR, body=f"Net N{i} unplaced",
                     stage="place", mid="ENCSP-1100", tid=2)
                 for i in range(5)]
              + [_ev(100, Severity.FATAL, body="placement aborted",
                     stage="place", mid="ENCSP-9000", tid=3)])
    d.insert_events(events)
    d.mark_phase_completed("parse")
    t2 = _tmpl(2, stage="place")
    t3 = _tmpl(3, stage="place", count=1)
    t3.severity_distribution = {"FATAL": 1}
    d.upsert_templates([t2, t3])
    d.upsert_enrichment(_enr(2))
    d.upsert_enrichment(_enr(3))
    d.mark_phase_completed("cluster")
    d.mark_phase_completed("enrich")

    resp = ('{"title":"Placement aborted after unplaced-net cascade",'
            '"summary":"Nets failed to place, then placement aborted.",'
            '"hypothesis":"Low utilization left nets unplaced, ending in '
            'the FATAL abort.","suggested_actions":["Check utilization"],'
            '"alternatives":[],"self_confidence":"medium",'
            '"kb_references":[],"evidence_event_lines":[50,100],'
            '"needs_more_context":null}')
    kb = SemanticDAO.open(db_path=str(tmp_path / "knowledge.db"))  # empty
    layer = AnalysisLayer(d, kb, AnalysisConfig(),
                          CallableLLMClient(lambda s, u: resp))
    res = layer.analyze(Target(kind=FindingKind.FATAL_EVENT,
                               primary_event_id=100))
    assert res.finding is not None, res.reason
    d.store_finding(res.finding, priority_score=9.0,
                    primary_event_id=100, prompt_hash="abc",
                    session_id="S-7")
    d.mark_phase_completed("analyze")

    stored = d.findings(kind="fatal_event")
    assert len(stored) == 1 and stored[0].priority_score == 9.0
    assert stored[0].prompt_hash == "abc"
    assert d.resume_phase is None                       # pipeline complete
    # G3: the analysis finding-store carried the chat session id.
    sess = d._c.execute("SELECT session_id FROM audit_log WHERE "
                         "event_type='finding_stored'").fetchone()
    assert sess[0] == "S-7"


def test_build_knowledge_db_and_semantic_lookups(tmp_path):
    kdir = tmp_path / "knowledge"
    (kdir / "message_ids").mkdir(parents=True)
    (kdir / "runbooks").mkdir(parents=True)
    (kdir / "message_ids" / "enc.yaml").write_text(
        "message_id: ENC-1100\n"
        "tool: innovus\n"
        "severity_hint: ERROR\n"
        "meaning: net has no driver\n"
        "common_causes:\n"
        "  - missing buffer\n"
        "  - bad constraint\n"
        "typical_fix: insert a buffer\n")
    (kdir / "message_ids" / "broken.yaml").write_text("not: valid\n")
    (kdir / "runbooks" / "drc.md").write_text(
        "---\nrunbook_id: RB-DRC\ntitle: DRC triage\n"
        "category: drc_violation\nstage: route\n---\n# DRC\nfix drc\n")
    dbp = str(tmp_path / "knowledge.db")
    summary = build_knowledge_db(str(kdir), dbp)
    assert summary["message_ids"] == 1 and summary["runbooks"] == 1
    assert summary["skipped"]                            # broken.yaml skipped

    kb = SemanticDAO.open(db_path=dbp)
    assert not kb.is_empty()
    m = kb.lookup_message_id("ENC-1100")
    assert m.tool == "innovus" and m.common_causes == [
        "missing buffer", "bad constraint"]
    assert kb.lookup("ENC-1100").message_id == "ENC-1100"
    assert kb.runbooks_by_category("drc_violation", 5)[0].runbook_id \
        == "RB-DRC"
    assert kb.exists("RB-DRC") and not kb.exists("nope")
    assert kb.known_message_ids() == {"ENC-1100"}


def test_missing_knowledge_db_is_empty_not_error(tmp_path):
    kb = SemanticDAO.open(db_path=str(tmp_path / "absent.db"))
    assert kb.is_empty()
    assert kb.lookup_by_stage("route", 3) == []


def test_procedural_finding_cache_ttl_and_pins(tmp_path):
    pdao = ProceduralDAO(StorageConfig(root=str(tmp_path),
                                       finding_cache_ttl_days=7),
                         model_name="qwen2.5:7b-instruct")
    f = _finding()
    pdao.put_finding_cache("h1", f)
    hit = pdao.get_finding_cache("h1", "v1")
    assert hit is not None and hit.finding_id == "F-001"
    assert pdao.get_finding_cache("h1", "v2") is None    # prompt_version pin
    assert pdao.get_finding_cache("h1", "v1", force=True) is None  # --force
    assert pdao.get_finding_cache("missing", "v1") is None
    pdao.close()


def test_finding_cache_expired_entry_is_miss(tmp_path):
    from logbuster.storage.procedural import FindingCache
    fc = FindingCache(str(tmp_path), "m", ttl_days=7)
    fc.put("h", _finding())
    old = (datetime.now() - timedelta(days=8)).isoformat()
    fc._conn.execute("UPDATE finding_cache SET created_at=?", (old,))
    fc._conn.commit()
    assert fc.get("h", "v1") is None
    assert any("expired" in a for a in fc.audit)
