"""Analysis layer — analysis_design.md §3-§16.

Same "fake the engine" stance as the enrichment suite: a scripted
in-process LLM client and in-memory DAOs, so the whole suite runs with no
model and no database. One test (or a tight cluster) per acceptance bullet
in §16 and per failure mode in §12.
"""

import json
from datetime import datetime

import pytest

from logbuster.clustering.template import Template
from logbuster.enrichment.schema import (Enrichment, EnrichmentStatus,
                                          SemanticCategory)
from logbuster.schema import Event, Severity
from logbuster.analysis import (
    AnalysisConfig,
    AnalysisLayer,
    CallableLLMClient,
    Confidence,
    Finding,
    FindingKind,
    FindingStatus,
    InMemoryEpisodicMemory,
    InMemoryKnowledgeBase,
    KBEntry,
    LLMTimeout,
    LLMUnreachable,
    PROMPT_VERSION,
    SchemaError,
    StageInfo,
    Target,
    build_context,
    clamp_to_ceiling,
    compute_confidence,
    estimate_tokens,
    generate_followups,
    normalize_hypothesis,
    render_report,
    validate_finding,
)
from logbuster.analysis import (apply_backing_cap, explain_confidence,
                                render_debug)
from logbuster.analysis.config import ConfidenceConfig
from logbuster.analysis.report import ReportStats
from logbuster.analysis.validation import strip_wrappers, validate_response


# --- helpers ---------------------------------------------------------

def ev(ln, sev=Severity.ERROR, body="something failed", tid=2,
       mid=None, stage="place"):
    return Event(line_no=ln, line_span=(ln, ln), raw_text=body,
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


def enrich(tid, *, sev="ERROR", cat=SemanticCategory.CONNECTIVITY_ISSUE,
           desc="nets unplaced", rci=True, status=EnrichmentStatus.OK):
    return Enrichment(tid, status, sev, cat, desc, rci, "m", "v1",
                      datetime.now())


def make_mem(events=None, templates=None, enrichments=None, **kw):
    events = events or (
        [ev(10, Severity.INFO, "starting place", 1)]
        + [ev(50 + i, Severity.ERROR, f"Net N{i} unplaced", 2, "ENCSP-1100")
           for i in range(5)]
        + [ev(100, Severity.FATAL, "placement aborted", 3, "ENCSP-9000")])
    templates = templates or [
        tmpl(2, mid="ENCSP-1100"),
        tmpl(3, sev="FATAL", count=1, text="placement aborted",
             mid="ENCSP-9000", first=100, last=100)]
    enrichments = enrichments if enrichments is not None else [
        enrich(2), enrich(3, sev="FATAL",
                          cat=SemanticCategory.CONVERGENCE_FAILURE,
                          desc="placement died", rci=False)]
    kw.setdefault("file_path", "run.log")
    kw.setdefault("tool", "innovus")
    kw.setdefault("stages", [StageInfo("place", 1, 100, False)])
    return InMemoryEpisodicMemory(events, templates, enrichments, **kw)


def make_kb(empty=False):
    if empty:
        return InMemoryKnowledgeBase([])
    return InMemoryKnowledgeBase([
        KBEntry("ENCSP-1100", "Net could not be placed: check floorplan "
                "utilization and region constraints.",
                category="connectivity_issue", stage="place",
                message_id="ENCSP-1100")])


GOOD = {
    "title": "Placement aborted after unplaced-net cascade",
    "summary": "Nets failed to place, then placement aborted.",
    "hypothesis": "Low floorplan utilization left ENCSP-1100 nets unplaced, "
                  "ending in the FATAL abort.",
    "suggested_actions": ["Check floorplan utilization",
                          "Verify placement region constraints"],
    "kb_references": ["ENCSP-1100"],
    "self_confidence": "medium",
    "alternatives": [],
    "evidence_event_lines": [50, 100],
}


def reply(**over):
    d = dict(GOOD)
    d.update(over)
    return json.dumps(d)


def layer(client_fn, cfg=None, mem=None, kb=None):
    return AnalysisLayer(mem or make_mem(), kb or make_kb(),
                         cfg or AnalysisConfig(),
                         CallableLLMClient(client_fn))


def scripted(*replies):
    box = {"i": 0}

    def fn(system, user):
        r = replies[min(box["i"], len(replies) - 1)]
        box["i"] += 1
        if isinstance(r, BaseException):
            raise r
        return r(system, user) if callable(r) else r
    return fn


# --- §3 schema invariants -------------------------------------------

def _finding(**kw):
    base = dict(finding_id="F-001", kind=FindingKind.FATAL_EVENT,
                prompt_version="v1", model_name="m",
                created_at=datetime.now(), title="t",
                summary="s", hypothesis="a real hypothesis here",
                suggested_actions=["do x"], self_confidence="low",
                confidence=Confidence.LOW)
    base.update(kw)
    return Finding(**base)


def test_validate_finding_accepts_well_formed():
    validate_finding(_finding())


def test_validate_finding_rejects_short_hypothesis():
    with pytest.raises(SchemaError):
        validate_finding(_finding(hypothesis="too short"))


def test_validate_finding_rejects_empty_actions():
    with pytest.raises(SchemaError):
        validate_finding(_finding(suggested_actions=[]))


def test_validate_finding_rejects_overlong_title():
    with pytest.raises(SchemaError):
        validate_finding(_finding(title="x" * 81))


def test_validate_finding_rejects_bad_enum_types():
    with pytest.raises(SchemaError):
        validate_finding(_finding(confidence="high"))
    with pytest.raises(SchemaError):
        validate_finding(_finding(self_confidence="very-high"))


def test_target_is_the_documented_shape():
    t = Target(kind=FindingKind.ERROR_CASCADE, primary_event_id=5,
               triggered_by_finding_id="F-002")
    assert t.kind is FindingKind.ERROR_CASCADE
    assert t.primary_template_id is None


# --- §4 context construction ----------------------------------------

def test_context_rejects_target_with_no_primary_evidence():
    b = build_context(Target(kind=FindingKind.GENERIC_ISSUE),
                      make_mem(), make_kb(), AnalysisConfig())
    assert b.rejected and "primary evidence" in b.rejected


def test_context_resolves_stage_from_line_when_absent():
    b = build_context(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100),
                      make_mem(), make_kb(), AnalysisConfig())
    assert b.stage == "place"
    assert "[PRIMARY EVIDENCE]" in b.user
    assert "[KNOWLEDGE BASE EXCERPTS]" in b.user


def test_context_dedupes_surrounding_by_template():
    # lines 50-54 share template 2 → only the first occurrence is rendered.
    b = build_context(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100),
                      make_mem(), make_kb(), AnalysisConfig())
    assert 50 in b.provided_lines
    assert not ({51, 52, 53, 54} & b.provided_lines)


def test_context_line_one_skips_surrounding_section():
    m = make_mem(events=[ev(1, Severity.FATAL, "died at start", 9)],
                 templates=[tmpl(9, sev="FATAL", first=1, last=1)],
                 enrichments=[enrich(9, sev="FATAL")])
    b = build_context(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=1), m, make_kb(),
                      AnalysisConfig())
    assert "[SURROUNDING EVENTS]" not in b.user      # §4.4


def test_context_missing_completion_uses_tail():
    b = build_context(Target(kind=FindingKind.MISSING_COMPLETION),
                      make_mem(), make_kb(), AnalysisConfig())
    # Tail window → the FATAL at line 100 is in scope even with no focal.
    assert 100 in b.provided_lines


def test_context_followup_includes_parent_ref():
    b = build_context(Target(kind=FindingKind.GENERIC_ISSUE,
                             primary_event_id=100,
                             triggered_by_finding_id="F-007"),
                      make_mem(), make_kb(), AnalysisConfig())
    assert "[FOLLOWUP CONTEXT]" in b.user and "F-007" in b.user


def test_context_stays_within_budget_and_shrinks_surrounding_first():
    # A flood of distinct templates would blow the budget; the shrink order
    # (surrounding first) must keep us within working_memory_budget_tokens.
    evs = [ev(i, Severity.ERROR, f"distinct error number {i} " + "x" * 80,
              tid=i) for i in range(1, 400)]
    tps = [tmpl(i, first=i, last=i) for i in range(1, 400)]
    m = make_mem(events=evs, templates=tps,
                 enrichments=[enrich(i) for i in range(1, 400)],
                 stages=[StageInfo("place", 1, 399, False)])
    cfg = AnalysisConfig()
    b = build_context(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=200), m, make_kb(), cfg)
    total = estimate_tokens(b.system) + estimate_tokens(b.user)
    assert total <= cfg.working_memory_budget_tokens
    assert "[KNOWLEDGE BASE EXCERPTS]" in b.user      # never shrunk
    assert "[PRIMARY EVIDENCE]" in b.user             # never shrunk


# --- §5 prompt ------------------------------------------------------

def test_prompt_version_recorded_on_finding():
    res = layer(scripted(reply())).analyze(
        Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100))
    assert res.finding.prompt_version == PROMPT_VERSION


def test_prompt_has_fixed_section_order():
    b = build_context(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100),
                      make_mem(), make_kb(), AnalysisConfig())
    u = b.user
    assert (u.index("[KNOWLEDGE BASE EXCERPTS]")
            < u.index("[STAGE CONTEXT]")
            < u.index("[PRIMARY EVIDENCE]")
            < u.index("[SURROUNDING EVENTS]")
            < u.index("[RELATED TEMPLATES]")
            < u.index("[YOUR TASK]"))


# --- §6 confidence --------------------------------------------------

def test_confidence_cannot_be_high_without_backing():
    # self=high only → score 2 → LOW. No KB, no evidence.
    assert compute_confidence("high", False, 0, False) is Confidence.LOW


def test_confidence_high_needs_kb_and_evidence():
    assert compute_confidence("high", True, 3, True) is Confidence.HIGH


def test_confidence_underclaimed_low_can_rise():
    # self=low(+0) + kb(+2) + 3 evidence(+2) + msgid(+1) = 5 → MEDIUM.
    assert compute_confidence("low", True, 3, True) is Confidence.MEDIUM


def test_confidence_thresholds_are_configurable():
    # Isolates the score→enum mapping: disable the orthogonal §6.2 backing
    # cap so it can't mask what the thresholds alone do.
    cc = ConfidenceConfig(high_threshold=3, medium_threshold=2,
                          low_threshold=1, require_backing_above_low=False)
    assert compute_confidence("high", False, 0, False, cc) is Confidence.MEDIUM


# --- §6.2 backing cap (audit R4) ------------------------------------

def test_backing_cap_pins_unbacked_to_low():
    # self=high(2) + 3 evidence(2) = score 4 → MEDIUM by thresholds, but no
    # KB and no known msg-id → §6.2 caps it to LOW.
    assert compute_confidence("high", False, 3, False) is Confidence.LOW
    # One backing signal is enough to release the cap.
    assert compute_confidence("high", False, 3, True) is Confidence.MEDIUM
    assert compute_confidence("high", True, 3, False) is Confidence.HIGH


def test_backing_cap_is_configurable_off():
    off = ConfidenceConfig(require_backing_above_low=False)
    assert compute_confidence("high", False, 3, False, off) is Confidence.MEDIUM


def test_apply_backing_cap_unit():
    assert apply_backing_cap(Confidence.HIGH, False, False) is Confidence.LOW
    assert apply_backing_cap(Confidence.MEDIUM, True, False) is Confidence.MEDIUM
    assert apply_backing_cap(Confidence.MEDIUM, False, True) is Confidence.MEDIUM
    assert apply_backing_cap(Confidence.LOW, False, False) is Confidence.LOW


def test_overconfident_llm_capped_to_low_without_backing():
    # End-to-end (audit R4): LLM claims "high" with evidence but the KB is
    # empty and the msg-id is unknown — nothing outside the model agrees, so
    # the finding is pinned LOW. Turning the cap off lets it rise again,
    # proving the cap (not the thresholds) is responsible.
    tgt = Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100)
    capped = layer(scripted(reply(self_confidence="high")),
                   kb=make_kb(empty=True)).analyze(tgt)
    assert capped.finding.self_confidence == "high"
    assert capped.finding.confidence is Confidence.LOW

    off = AnalysisConfig(confidence=ConfidenceConfig(
        require_backing_above_low=False))
    risen = layer(scripted(reply(self_confidence="high")), off,
                  kb=make_kb(empty=True)).analyze(tgt)
    assert risen.finding.confidence is Confidence.MEDIUM


# --- C3 parser_confidence signal ------------------------------------

def test_parser_conf_component_present_only_when_known():
    # Omitted entirely when the signal is unavailable (None) — keeps the
    # breakdown a faithful additive sum.
    _, b_none = explain_confidence("low", True, 1, False)
    assert "parser_conf" not in b_none
    # A clean parse adds +1; the generic-fallback parse adds 0 but is shown.
    _, b_ok = explain_confidence("low", True, 1, False,
                                 primary_parser_conf_ok=True)
    assert b_ok["parser_conf"] == 1
    assert b_ok["total"] == sum(v for k, v in b_ok.items() if k != "total")
    _, b_lo = explain_confidence("low", True, 1, False,
                                 primary_parser_conf_ok=False)
    assert b_lo["parser_conf"] == 0


def test_parser_conf_downweights_generic_parse_end_to_end():
    # Two runs identical but for the primary event's parser_confidence.
    # Base score (self=low 0 + kb 2 + evidence 1 + msg_id 0) = 3 = LOW; the
    # clean parse's +1 lifts it across medium_threshold(4) to MEDIUM, the
    # generic-fallback parse (0.5 ≤ 0.7) does not. kb backing is present so
    # the §6.2 cap doesn't interfere.
    def mem_with_conf(conf):
        evs = ([ev(10, Severity.INFO, "starting place", 1)]
               + [ev(50 + i, Severity.ERROR, f"Net N{i} unplaced", 2,
                      "ENCSP-1100") for i in range(5)]
               + [Event(line_no=100, line_span=(100, 100),
                        raw_text="placement aborted", tool="innovus",
                        tool_version="21.1", parser_name="InnovusParser",
                        parser_confidence=conf, timestamp=None,
                        severity=Severity.FATAL, severity_raw=None,
                        message_id="ENCSP-9000", stage="place",
                        command_context=None, body="placement aborted",
                        template_id=3)])
        return make_mem(events=evs)

    tgt = Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100)
    clean = layer(scripted(reply(self_confidence="low")),
                  mem=mem_with_conf(1.0)).analyze(tgt)
    weak = layer(scripted(reply(self_confidence="low")),
                 mem=mem_with_conf(0.5)).analyze(tgt)
    assert clean.finding.confidence.rank > weak.finding.confidence.rank


# --- §7 limited tool use --------------------------------------------

def test_followup_retrieval_is_one_round_then_stops():
    r1 = reply(needs_more_context={"around_line": 50,
                                   "reason": "see earlier"})
    # second response also asks for more — must be ignored (§7.1 step 4).
    r2 = reply(needs_more_context={"around_line": 10, "reason": "again"})
    lay = layer(scripted(r1, r2))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.OK
    assert res.finding.used_followup_retrieval
    assert lay.llm_calls == 2                          # exactly two
    assert any("followup retrieval line 50" in a for a in lay.audit)


def test_followup_retrieval_bad_line_is_ignored():
    r1 = reply(needs_more_context={"around_line": 999999,
                                   "reason": "out of range"})
    lay = layer(scripted(r1))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.OK            # first response stands
    assert lay.llm_calls == 1
    assert any("ignored needs_more_context" in a for a in lay.audit)


def test_followup_retrieval_can_be_disabled():
    cfg = AnalysisConfig()
    cfg.enable_followup_retrieval = False
    r1 = reply(needs_more_context={"around_line": 50, "reason": "x"})
    lay = layer(scripted(r1), cfg)
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.OK
    assert lay.llm_calls == 1
    assert not res.finding.used_followup_retrieval


# --- §8 validation --------------------------------------------------

def test_strip_wrappers_recovers_fenced_object():
    assert json.loads(strip_wrappers('```json\n{"a":1}\n```')) == {"a": 1}
    assert json.loads(strip_wrappers('here you go {"a":1} thanks')) == {"a": 1}


def test_invalid_json_retried_once_then_failed():
    lay = layer(scripted("not json", "still not json"))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.FAILED
    assert lay.llm_calls == 2                          # one retry only
    assert any("reformat retry" in a for a in lay.audit)


def test_invalid_json_then_valid_recovers():
    lay = layer(scripted("garbage", reply()))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.OK


def test_schema_violation_retried_with_reason():
    bad = json.dumps({"title": "t"})                   # missing fields
    lay = layer(scripted(bad, bad))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.FAILED
    assert any("missing-fields" in a for a in lay.audit)


def test_phantom_kb_refs_and_lines_are_stripped_and_logged():
    lay = layer(scripted(reply(kb_references=["ENCSP-1100", "FAKE-9"],
                               evidence_event_lines=[50, 88888])))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.finding.kb_references == ["ENCSP-1100"]
    assert res.finding.evidence_event_lines == [50]
    assert any("phantom kb_references" in a for a in lay.audit)
    assert any("phantom evidence_event_lines" in a for a in lay.audit)


def test_quality_gate_short_hypothesis_rejected_no_retry():
    lay = layer(scripted(reply(hypothesis="bad")))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.REJECTED
    assert lay.llm_calls == 1                          # §8.4 no retry


def test_quality_gate_empty_actions_rejected():
    lay = layer(scripted(reply(suggested_actions=[])))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.REJECTED


def test_duplicate_hypothesis_rejected_across_targets():
    lay = layer(scripted(reply(), reply()))
    a = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                           primary_event_id=100))
    b = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                           primary_event_id=50))
    assert a.status is FindingStatus.OK
    assert b.status is FindingStatus.REJECTED
    assert "duplicate" in b.reason


def test_title_and_summary_truncated_silently():
    lay = layer(scripted(reply(title="T" * 200, summary="S" * 900)))
    f = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                           primary_event_id=100)).finding
    assert len(f.title) == 80 and len(f.summary) == 500
    validate_finding(f)


def test_llm_timeout_marks_target_failed():
    lay = layer(scripted(LLMTimeout("slow")))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    assert res.status is FindingStatus.FAILED
    assert "timeout" in res.reason


def test_llm_unreachable_halts_layer_gracefully():
    lay = layer(scripted(LLMUnreachable("refused"), reply()))
    r1 = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                            primary_event_id=100))
    r2 = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                            primary_event_id=50))
    assert r1.status is FindingStatus.FAILED and lay.halted
    assert r2.status is FindingStatus.FAILED            # short-circuited
    assert lay.llm_calls == 1                           # not hammered


# --- §9 follow-up generation ----------------------------------------

def test_followup_on_named_message_id_in_hypothesis():
    # FATAL target; hypothesis names ENCSP-1100 which is in the log. Make it
    # not a kb_reference so rule 1 fires.
    lay = layer(scripted(reply(
        hypothesis="The ENCSP-1100 nets are the trigger of this abort.",
        kb_references=[])))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    kinds = [(t.kind, t.message_id) for t in res.followups]
    assert (FindingKind.GENERIC_ISSUE, "ENCSP-1100") in kinds


def test_missing_completion_spawns_last_error_followup():
    lay = layer(scripted(reply()))
    res = lay.analyze(Target(kind=FindingKind.MISSING_COMPLETION))
    assert any(t.line_no == 100 for t in res.followups)   # the FATAL


def test_followups_capped_at_max_per_finding():
    lay = layer(scripted(reply(
        hypothesis="ENCSP-1100 and ENCSP-9000 both contribute here.",
        kb_references=[], self_confidence="low",
        evidence_event_lines=[])))
    res = lay.analyze(Target(kind=FindingKind.ERROR_CASCADE,
                             primary_event_id=100, line_no=100))
    assert len(res.followups) <= AnalysisConfig().followups.max_per_finding


def test_no_recursion_followup_of_followup_spawns_nothing():
    lay = layer(scripted(reply(
        hypothesis="ENCSP-1100 still looks suspicious here.",
        kb_references=[])))
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100,
                             triggered_by_finding_id="F-001"))
    assert res.followups == []                          # §9.3 depth-2 cap


def test_confidence_ceiling_inherited_by_followup():
    # Parent LOW; child would compute HIGH but is clamped to MEDIUM (§9.2).
    lay = layer(scripted(
        reply(self_confidence="low", kb_references=[],
              evidence_event_lines=[]),                  # parent → LOW-ish
        reply(self_confidence="high")))                  # child strong
    lay._conf_by_id["F-PARENT"] = Confidence.LOW
    child = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                               primary_event_id=100,
                               triggered_by_finding_id="F-PARENT"))
    assert child.finding.confidence.rank <= Confidence.MEDIUM.rank


def test_clamp_to_ceiling_rule():
    assert clamp_to_ceiling(Confidence.HIGH, Confidence.LOW) \
        is Confidence.MEDIUM
    assert clamp_to_ceiling(Confidence.LOW, Confidence.HIGH) \
        is Confidence.LOW


# --- §10 report -----------------------------------------------------

def test_report_is_deterministic_same_findings_same_bytes():
    f1 = _finding(finding_id="F-001", confidence=Confidence.HIGH,
                  severity="ERROR", stage="place")
    f2 = _finding(finding_id="F-002", confidence=Confidence.MEDIUM,
                  severity="FATAL", stage="route")
    meta = make_mem().file_meta()
    a = render_report([f1, f2], meta, ReportStats())
    b = render_report([f2, f1], meta, ReportStats())     # order-independent
    assert a == b
    assert "## High Confidence Findings" in a
    assert "## Medium Confidence Findings" in a


def test_report_orders_by_severity_then_stage():
    meta = make_mem().file_meta()                        # stages: [place]
    hi_fatal = _finding(finding_id="F-002", confidence=Confidence.HIGH,
                        severity="FATAL", stage="place")
    hi_warn = _finding(finding_id="F-001", confidence=Confidence.HIGH,
                       severity="WARN", stage="place")
    out = render_report([hi_warn, hi_fatal], meta, ReportStats())
    assert out.index("F-002") < out.index("F-001")       # FATAL before WARN


def test_report_notes_empty_kb_and_no_stages():
    # Stage detection failed everywhere: events carry no stage at all (§12).
    evs = [ev(50 + i, Severity.ERROR, f"Net N{i} unplaced", 2,
              "ENCSP-1100", stage=None) for i in range(5)]
    evs.append(ev(100, Severity.FATAL, "placement aborted", 3,
                  "ENCSP-9000", stage=None))
    m = make_mem(events=evs,
                 templates=[tmpl(2, stage="<none>", mid="ENCSP-1100"),
                            tmpl(3, sev="FATAL", count=1, stage="<none>",
                                 text="placement aborted", mid="ENCSP-9000",
                                 first=100, last=100)],
                 enrichments=[enrich(2), enrich(3, sev="FATAL")],
                 stages=[])
    lay = layer(scripted(reply()), kb=make_kb(empty=True), mem=m)
    res = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100))
    out = lay.report([res])
    assert "knowledge base is empty" in out
    assert "stage detection" in out


# --- §12 misc failure modes -----------------------------------------

def test_id_collision_is_retried():
    lay = layer(scripted(reply(), reply(hypothesis="A different second "
                                        "hypothesis to avoid the dup gate.")))
    lay.id_exists = lambda fid: fid == "F-001"           # storage says taken
    a = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                           primary_event_id=100))
    b = lay.analyze(Target(kind=FindingKind.FATAL_EVENT,
                           primary_event_id=50))
    assert a.finding.finding_id == "F-002"               # skipped F-001
    assert b.finding.finding_id == "F-003"


def test_stage_detection_failed_everywhere_still_produces_findings():
    evs = [ev(i, Severity.ERROR, f"err {i}", tid=2, stage=None)
           for i in (50, 51, 52)]
    evs.append(ev(100, Severity.FATAL, "boom", tid=3, stage=None))
    m = make_mem(events=evs,
                 templates=[tmpl(2, stage="<none>"),
                            tmpl(3, sev="FATAL", count=1, stage="<none>",
                                 first=100, last=100)],
                 enrichments=[enrich(2), enrich(3, sev="FATAL")],
                 stages=[])
    res = AnalysisLayer(m, make_kb(), AnalysisConfig(),
                        CallableLLMClient(scripted(reply()))).analyze(
        Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100))
    assert res.status is FindingStatus.OK
    assert res.finding.stage == "unknown"


def test_analyze_all_drives_followups_and_renders():
    lay = layer(scripted(
        reply(hypothesis="ENCSP-1100 nets trigger the abort cascade.",
              kb_references=[]),
        reply(hypothesis="Floorplan region too small for ENCSP-1100 nets.")))
    results = lay.analyze_all([Target(kind=FindingKind.FATAL_EVENT,
                                      primary_event_id=100)])
    assert len(results) >= 2                              # seed + followup
    assert results[0].status is FindingStatus.OK
    out = lay.report(results)
    assert out.startswith("# Log Analysis Report")


def test_disabled_layer_is_a_no_op():
    cfg = AnalysisConfig()
    cfg.enabled = False
    res = layer(scripted(reply()), cfg).analyze(
        Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100))
    assert res.status is FindingStatus.FAILED
    assert "disabled" in res.reason


# --- misc unit ------------------------------------------------------

def test_normalize_hypothesis_collapses_cosmetic_differences():
    assert (normalize_hypothesis("The  FOO failed!!!")
            == normalize_hypothesis("the foo failed"))


# --- debug mode -----------------------------------------------------

def _dbg_cfg():
    c = AnalysisConfig()
    c.debug = True
    return c


def test_debug_off_by_default_zero_trace():
    lay = layer(scripted(reply()))
    lay.analyze(Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100))
    assert len(lay.debug) == 0                        # no overhead when off


def test_debug_captures_prompt_raw_and_confidence_math():
    raw = reply(self_confidence="high")
    lay = layer(scripted(raw), _dbg_cfg())
    lay.analyze(Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100))
    assert len(lay.debug) == 1
    rec = lay.debug.records[0]
    assert rec.status == "ok" and rec.finding_id == "F-001"
    # the actual prompt + verbatim model response are captured
    assert rec.llm_calls[0].label == "primary"
    assert "[PRIMARY EVIDENCE]" in rec.llm_calls[0].user
    assert rec.llm_calls[0].raw == raw
    # the §6 arithmetic is visible: self=high(2) + kb(2) + evidence(1) +
    # parser_conf(1, clean Innovus parse) = 6 → HIGH (kb-backed, uncapped).
    assert rec.confidence_inputs["self"] == "high"
    assert rec.confidence_inputs["primary_parser_conf"] == 1.0
    assert rec.confidence_breakdown["parser_conf"] == 1      # audit C3
    assert rec.confidence_breakdown["total"] == \
        sum(v for k, v in rec.confidence_breakdown.items() if k != "total")
    assert rec.confidence_final == "high"
    assert rec.confidence_backing_cap is False               # kb-backed
    out = render_debug(lay.debug)
    assert "# Analysis Debug Trace" in out
    assert "**Raw response:**" in out and "Confidence (§6)" in out
    assert "primary_parser_conf=" in out


def test_debug_records_reformat_retry_and_rejection():
    lay = layer(scripted("not json", reply()), _dbg_cfg())
    lay.analyze(Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100))
    labels = [c.label for c in lay.debug.records[0].llm_calls]
    assert labels == ["primary", "reformat-retry"]

    lay2 = layer(scripted(reply(hypothesis="bad")), _dbg_cfg())
    r = lay2.analyze(Target(kind=FindingKind.FATAL_EVENT,
                            primary_event_id=100))
    assert r.status is FindingStatus.REJECTED
    assert lay2.debug.records[0].validation_outcome == "quality_fail"


def test_debug_records_context_rejection_before_llm():
    lay = layer(scripted(reply()), _dbg_cfg())
    lay.analyze(Target(kind=FindingKind.GENERIC_ISSUE))   # no primary
    rec = lay.debug.records[0]
    assert rec.rejected and not rec.llm_calls
    assert "Rejected before LLM" in render_debug(lay.debug)


def test_explain_confidence_breakdown_matches_compute():
    conf, b = explain_confidence("high", True, 3, True)
    assert conf is Confidence.HIGH
    assert b == {"self": 2, "kb": 2, "evidence": 2, "msg_id": 1, "total": 7}


def test_render_debug_is_deterministic():
    a = layer(scripted(reply()), _dbg_cfg())
    a.analyze(Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100))
    b = layer(scripted(reply()), _dbg_cfg())
    b.analyze(Target(kind=FindingKind.FATAL_EVENT, primary_event_id=100))
    # created_at differs between findings but the debug trace itself is
    # prompt/response/decision data — stable.
    assert render_debug(a.debug) == render_debug(b.debug)


def test_validate_response_coerces_bad_self_confidence():
    b = build_context(Target(kind=FindingKind.FATAL_EVENT,
                             primary_event_id=100),
                      make_mem(), make_kb(), AnalysisConfig())
    vr = validate_response(reply(self_confidence="super"), b, make_kb(),
                           AnalysisConfig(), set())
    assert vr.outcome == "ok"
    assert vr.fields["self_confidence"] == "low"
