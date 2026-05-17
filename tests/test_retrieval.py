"""Retrieval layer — retrieval_design.md §3-§16.

Same "fake the engine" stance as the rest of the suite: in-memory DAOs, the
dependency-free hashing embedder, a scripted in-process intent client — so
the whole suite runs with no model and no database. One test (or a tight
cluster) per §16 acceptance bullet and per §13 failure mode.
"""

import json
import os
from datetime import datetime

import pytest

from logbuster.clustering.template import Template
from logbuster.enrichment.schema import (Enrichment, EnrichmentStatus,
                                          SemanticCategory)
from logbuster.schema import Event, Severity
from logbuster.retrieval import (
    Candidate,
    CallableLLMClient,
    ConversationTurn,
    HashingEmbedder,
    InMemoryRetrievalKB,
    InMemoryRetrievalMemory,
    LLMUnreachable,
    ListAuditSink,
    RetrievalConfig,
    RetrievalLayer,
    RetrievedIds,
    RetrievedKBEntry,
    StructuredIntent,
    VectorIndex,
    build_vector_index,
    fuse,
    input_budget,
    kb_from_semantic_dao,
    keyword_signal,
    load_or_build,
    parse_intent,
    run_signals,
    severity_meets,
    sidecar_path_for,
    structured_signal,
    validate_intent,
    validate_retrieved_context,
    vector_signal,
)
from logbuster.retrieval.schema import SchemaError


# --- builders --------------------------------------------------------

def ev(ln, sev=Severity.ERROR, body="something failed", tid=2,
       mid=None, stage="place"):
    return Event(line_no=ln, line_span=(ln, ln), raw_text="raw " + body,
                 tool="innovus", tool_version="21.1",
                 parser_name="InnovusParser", parser_confidence=1.0,
                 timestamp=None, severity=sev, severity_raw=None,
                 message_id=mid, stage=stage, command_context=None,
                 body=body, template_id=tid)


def tmpl(tid, *, sev="ERROR", count=5, text="Net <NET> unplaced",
         stage="place", mid=None, first=50, last=54):
    t = Template(template_id=tid, tool="innovus", template_str=text)
    t.event_count = count
    t.severity_distribution = {sev: count}
    t.stage_distribution = {stage: count}
    t.first_line, t.last_line = first, last
    if mid:
        t.message_id_distribution = {mid: count}
    return t


def enr(tid, *, sev="ERROR", cat=SemanticCategory.CONNECTIVITY_ISSUE,
        desc="nets could not be placed", rci=True):
    return Enrichment(tid, EnrichmentStatus.OK, sev, cat, desc, rci,
                      "m", "v1", datetime.now())


def make_mem():
    events = (
        [ev(10, Severity.INFO, "starting place", 1)]
        + [ev(50 + i, Severity.ERROR, f"Net N{i} unplaced", 2, "ENCSP-1100")
           for i in range(5)]
        + [ev(80, Severity.WARN, "route congestion high", 4, stage="route")]
        + [ev(100, Severity.FATAL, "placement aborted", 3, "ENCSP-9000")])
    templates = [
        tmpl(1, sev="INFO", count=1, text="starting place", first=10,
             last=10),
        tmpl(2, mid="ENCSP-1100"),
        tmpl(4, sev="WARN", count=1, text="route congestion <N>",
             stage="route", first=80, last=80),
        tmpl(3, sev="FATAL", count=1, text="placement aborted",
             mid="ENCSP-9000", first=100, last=100)]
    enrichments = [enr(2), enr(3, sev="FATAL",
                              cat=SemanticCategory.CONVERGENCE_FAILURE,
                              desc="placement gave up", rci=True)]
    return InMemoryRetrievalMemory(events, templates, enrichments,
                                   file_path="x.log", tool="innovus")


def layer(mem=None, kb=None, **kw):
    mem = mem if mem is not None else make_mem()
    kb = kb if kb is not None else InMemoryRetrievalKB()
    kw.setdefault("embedder", HashingEmbedder(128))
    return RetrievalLayer(mem, kb, **kw)


# --- §16: StructuredIntent heuristic parse (no LLM) ------------------

def test_heuristic_parses_stage_severity_msgid_time_followup():
    mem = make_mem()
    cfg = RetrievalConfig()
    i = parse_intent(
        "why did the route stage fail with ENCSP-1100 errors at the end?",
        mem, cfg, client=None)
    assert i.stage == "route"
    assert i.severity_floor == "ERROR"
    assert i.message_id == "ENCSP-1100"
    assert i.time_hint == "end"
    assert i.llm_assisted is False
    validate_intent(i)

    f = parse_intent("tell me more about that", mem, cfg, client=None)
    assert f.is_followup is True
    bare = parse_intent("why?", mem, cfg, client=None)
    assert bare.is_followup is True


def test_unanswerable_from_log_detected_heuristically():
    i = parse_intent("what is the gate count of the final netlist?",
                     make_mem(), RetrievalConfig(), client=None)
    assert i.unanswerable_from_log is True


def test_validate_intent_tripwire():
    bad = StructuredIntent(keywords=["x"], severity_floor="LOUD")
    with pytest.raises(SchemaError):
        validate_intent(bad)


# --- §16/§4.2: the single optional intent LLM call -------------------

def test_intent_llm_fires_only_when_ambiguous():
    calls = []

    def fake(sys, usr):
        calls.append(usr)
        return json.dumps({"keywords": ["congestion", "optimization"],
                           "stage": None, "severity_floor": None,
                           "message_id": None, "time_hint": None,
                           "focus": "routing congestion question",
                           "unanswerable_from_log": False})

    cfg = RetrievalConfig()
    client = CallableLLMClient(fake)
    # Specific question (has a severity word) → NOT ambiguous → no call.
    parse_intent("why did placement fail", make_mem(), cfg, client)
    assert calls == []
    # Vague, wordy, no stage/sev/msgid, ≥6 residual keywords → one call.
    i = parse_intent(
        "explain behaviour around congestion optimization iteration "
        "convergence routing topology decisions please", make_mem(), cfg,
        client)
    assert len(calls) == 1
    assert i.llm_assisted is True


def test_intent_llm_invalid_falls_back_to_heuristic():
    client = CallableLLMClient(lambda s, u: "not json at all")
    i = parse_intent(
        "explain behaviour around congestion optimization iteration "
        "convergence routing topology decisions please", make_mem(),
        RetrievalConfig(), client)
    assert i.llm_assisted is False          # §4.2 clean fallback
    validate_intent(i)


def test_intent_llm_unreachable_falls_back():
    def boom(s, u):
        raise LLMUnreachable("connection refused")

    i = parse_intent(
        "explain behaviour around congestion optimization iteration "
        "convergence routing topology decisions please", make_mem(),
        RetrievalConfig(), CallableLLMClient(boom))
    assert i.llm_assisted is False
    validate_intent(i)


# --- §16: the three signals, independently testable ------------------

def test_keyword_signal_ranks_by_density_and_count():
    cands = keyword_signal(
        StructuredIntent(keywords=["unplaced"]), make_mem(),
        RetrievalConfig())
    assert cands and cands[0].template_id == 2
    assert cands[0].per_signal_rank["keyword"] == 1


def test_structured_signal_filters_by_severity_and_stage():
    mem = make_mem()
    err = structured_signal(
        StructuredIntent(severity_floor="ERROR"), mem, RetrievalConfig())
    tids = {c.template_id for c in err}
    assert 2 in tids and 3 in tids and 1 not in tids and 4 not in tids
    # message-id intent resolves to events (§15.1).
    evd = structured_signal(
        StructuredIntent(message_id="ENCSP-1100"), mem, RetrievalConfig())
    assert evd and all(c.kind == "event" for c in evd)


def test_vector_signal_handles_paraphrase_and_degrades():
    mem = make_mem()
    emb = HashingEmbedder(128)
    idx = build_vector_index(mem, emb)
    hits = vector_signal(StructuredIntent(keywords=["unplaced"],
                                          focus="net unplaced"),
                         mem, idx, emb, RetrievalConfig())
    assert hits and any(c.template_id == 2 for c in hits)
    # §6.4: no index → empty, no crash.
    assert vector_signal(StructuredIntent(focus="x"), mem, None, emb,
                         RetrievalConfig()) == []


def test_severity_ordering():
    assert severity_meets("FATAL", "ERROR")
    assert severity_meets("ERROR", "ERROR")
    assert not severity_meets("WARN", "ERROR")
    assert not severity_meets("UNKNOWN", "WARN")


# --- §16/§7: RRF fusion, configurable, multi-signal boost ------------

def test_rrf_multi_signal_agreement_boosts_rank():
    # A is #1 in one signal; B is #2 in two signals — agreement must win.
    a = Candidate(kind="template", template_id=1)
    a.per_signal_rank = {"keyword": 1}
    a.signals = ["keyword"]
    b1 = Candidate(kind="template", template_id=2)
    b1.per_signal_rank = {"keyword": 2}
    b1.signals = ["keyword"]
    b2 = Candidate(kind="template", template_id=2)
    b2.per_signal_rank = {"vector": 2}
    b2.signals = ["vector"]
    fused = fuse({"keyword": [a, b1], "vector": [b2]}, RetrievalConfig())
    assert fused[0].template_id == 2          # multi-signal agreement
    assert set(fused[0].signals) == {"keyword", "vector"}


def test_fusion_weights_are_configurable():
    c = Candidate(kind="template", template_id=9)
    c.per_signal_rank = {"vector": 1}
    c.signals = ["vector"]
    cfg = RetrievalConfig()
    base = fuse({"vector": [c]}, cfg)[0].fused_score
    c2 = Candidate(kind="template", template_id=9)
    c2.per_signal_rank = {"vector": 1}
    c2.signals = ["vector"]
    cfg.fusion.w_vector = 0.0
    assert fuse({"vector": [c2]}, cfg)[0].fused_score < base


# --- §16/§8: budgeted assembly provably fits; never drops anchors ----

def test_assembly_fits_budget_and_keeps_anchors():
    kb = InMemoryRetrievalKB([RetrievedKBEntry(
        "ENCSP-1100", "Net could not be placed; widen the floorplan.",
        provisional=False, message_id="ENCSP-1100")])
    cfg = RetrievalConfig()
    cfg.working_memory_budget_tokens = 800 + 175   # input_budget ≈ 175
    lyr = layer(kb=kb, config=cfg)
    ctx = lyr.retrieve("why did placement fail with unplaced nets and "
                       "errors", session_id="s1")
    ib = input_budget(cfg)
    assert ctx.token_estimate <= ib
    validate_retrieved_context(ctx, ib)       # the §16 hard guarantee
    assert "[SYSTEM]" in ctx.text and "[QUESTION]" in ctx.text
    assert "ENCSP-1100" in ctx.text            # verified KB never dropped
    assert ctx.sections_dropped               # something had to give


def test_assembly_default_budget_full_context():
    lyr = layer()
    ctx = lyr.retrieve("why did placement fail with unplaced nets?")
    assert ctx.empty is False
    assert 2 in ctx.retrieved_ids.template_ids
    assert ctx.token_estimate <= input_budget(lyr.config)


def test_validate_retrieved_context_tripwire():
    lyr = layer()
    ctx = lyr.retrieve("why did placement fail with unplaced nets?")
    with pytest.raises(SchemaError):
        validate_retrieved_context(ctx, 1)     # 1-token budget can't fit


# --- §16: provisional KB marked, content-only, zero confidence -------

def test_provisional_kb_marked_and_flagged():
    kb = InMemoryRetrievalKB([RetrievedKBEntry(
        "ENCSP-1100", "Likely a missing region constraint.",
        provisional=True, message_id="ENCSP-1100")])
    lyr = layer(kb=kb)
    ctx = lyr.retrieve("why did placement fail with unplaced nets ENCSP-1100")
    assert ctx.provisional_kb_present is True
    assert "[provisional KB entry — unverified]" in ctx.text
    # The locked zero-confidence instruction is propagated to chat (§8.1).
    assert "must NOT increase how confident" in ctx.text


# --- §16/§9: honest emptiness ---------------------------------------

def test_honest_emptiness_explicit_note_not_padding():
    lyr = layer()
    ctx = lyr.retrieve("did the quux subsystem frobnicate the wibble?")
    assert ctx.empty is True
    assert ctx.gap_note is not None
    assert "No events in this log clearly match" in ctx.text
    assert "highest-severity issues found" in ctx.text


def test_unanswerable_short_circuits_to_gap():
    lyr = layer()
    ctx = lyr.retrieve("is my floorplan good and what is the gate count?")
    assert ctx.empty is True
    assert "does not contain" in ctx.gap_note
    # short-circuited: no signals were even run.
    assert "retrieval_signals" not in lyr._sink.types()


def test_absent_message_id_noted_in_gap():
    lyr = layer()
    ctx = lyr.retrieve("what about FOO-9999 in this run")
    assert ctx.empty is True
    assert "FOO-9999 does not appear" in ctx.gap_note


# --- §16/§10: follow-up resolution ----------------------------------

def test_followup_resolves_to_prior_turn_ids():
    lyr = layer()
    ctx1 = lyr.retrieve("why did placement fail with unplaced nets?",
                        session_id="s")
    assert ctx1.retrieved_ids.template_ids
    history = [
        ConversationTurn("user", "why did placement fail", datetime.now(),
                         RetrievedIds()),
        ConversationTurn("assistant", "because nets were unplaced",
                         datetime.now(), ctx1.retrieved_ids)]
    ctx2 = lyr.retrieve("tell me more about that", session_id="s",
                        history=history)
    assert not ctx2.empty
    # Deterministically resolves to the prior turn's actual templates.
    assert set(ctx2.retrieved_ids.template_ids) & set(
        ctx1.retrieved_ids.template_ids)


def test_followup_with_no_prior_turn_clears_flag():
    lyr = layer()
    ctx = lyr.retrieve("tell me more about that", session_id="s",
                       history=[])
    assert ctx.intent.is_followup is False    # §13: cleared, fresh retrieve


# --- §16/§12: chat audit trail, every row session-stamped -----------

def test_audit_emits_all_event_types_with_session():
    sink = ListAuditSink()
    lyr = layer(audit_sink=sink)
    lyr.retrieve("why did placement fail with unplaced nets?",
                 session_id="sess-42")
    types = set(sink.types())
    assert {"chat_turn_received", "intent_parsed", "retrieval_signals",
            "retrieval_fused", "context_assembled"} <= types
    assert all(sid == "sess-42" for _, _, sid in sink.rows)   # G3


def test_audit_empty_event_on_honest_emptiness():
    sink = ListAuditSink()
    lyr = layer(audit_sink=sink)
    lyr.retrieve("did the quux subsystem frobnicate?", session_id="s")
    assert "retrieval_empty" in sink.types()


# --- §16/§6 + §13: vector sidecar lifecycle -------------------------

def test_vector_sidecar_builds_loads_and_is_separate(tmp_path):
    logf = str(tmp_path / "run.log")
    open(logf, "w").close()
    cfg = RetrievalConfig()
    emb = HashingEmbedder(96)
    mem = make_mem()
    side = sidecar_path_for(logf, cfg)
    assert side.endswith(".vec") and side != logf + ".db"

    idx1 = load_or_build(mem, cfg, emb, logf)
    assert idx1 is not None and os.path.exists(side)
    idx2 = load_or_build(mem, cfg, emb, logf)   # reused from sidecar
    assert idx2 is not None and idx2.model_id == emb.model_id


def test_vector_sidecar_corrupt_rebuilds_never_crashes(tmp_path):
    logf = str(tmp_path / "run.log")
    open(logf, "w").close()
    cfg = RetrievalConfig()
    emb = HashingEmbedder(96)
    side = sidecar_path_for(logf, cfg)
    with open(side, "w") as fh:
        fh.write("}{ not json")
    assert VectorIndex.load(side, emb.model_id) is None
    idx = load_or_build(make_mem(), cfg, emb, logf)   # rebuilds, no error
    assert idx is not None


def test_vector_model_change_forces_rebuild(tmp_path):
    logf = str(tmp_path / "run.log")
    open(logf, "w").close()
    cfg = RetrievalConfig()
    load_or_build(make_mem(), cfg, HashingEmbedder(64), logf)
    side = sidecar_path_for(logf, cfg)
    # A different model id must not load the stale sidecar (§6.3).
    assert VectorIndex.load(side, HashingEmbedder(128).model_id) is None


def test_vector_disabled_or_no_embedder_degrades():
    mem = make_mem()
    cfg = RetrievalConfig()
    cfg.vector.enabled = False
    assert load_or_build(mem, cfg, HashingEmbedder(64), None) is None
    assert load_or_build(mem, RetrievalConfig(), None, None) is None
    # Layer still answers on keyword+structured only.
    lyr = RetrievalLayer(mem, InMemoryRetrievalKB(), embedder=None)
    ctx = lyr.retrieve("why did placement fail with unplaced nets errors")
    assert ctx.empty is False
    assert any("vector: index unavailable" in a for a in lyr.audit)


# --- §13: failure-mode coverage --------------------------------------

def test_all_signals_empty_is_honest_not_failure():
    lyr = layer()
    ctx = lyr.retrieve("zzz nonexistent gibberish token wobble")
    assert ctx.empty is True and ctx.gap_note is not None
    validate_retrieved_context(ctx, input_budget(lyr.config))


def test_kb_from_semantic_dao_surfaces_provisional():
    class FakeMID:
        message_id = "ENCSP-1100"
        meaning = "net unplaced"
        common_causes = ["tight floorplan"]
        typical_fix = "widen rows"
        provisional = True

    class FakeDAO:
        def lookup_message_id(self, m):
            return FakeMID() if m == "ENCSP-1100" else None

        def is_empty(self):
            return False

    kb = kb_from_semantic_dao(FakeDAO())
    e = kb.lookup("ENCSP-1100")
    assert e is not None and e.provisional is True
    assert "Common causes" in e.text and kb.lookup("NOPE") is None


def test_no_new_dependency_pure_stdlib():
    # The whole layer ran above with no model and no DB; assert the embedder
    # itself is dependency-free and deterministic (the §6 fallback).
    e = HashingEmbedder(32)
    v1 = e.embed(["net unplaced"])[0]
    v2 = e.embed(["net unplaced"])[0]
    assert v1 == v2 and len(v1) == 32
    assert abs(sum(x * x for x in v1) - 1.0) < 1e-9   # L2-normalized
