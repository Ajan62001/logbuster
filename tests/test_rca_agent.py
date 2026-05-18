"""RCA agent loop + causal seeding + deterministic causal synthesis.

Verifies the work in the "Achieving RCA" plan: the causal-aware
:class:`Seeder` (incl. the latent ``MISSING_COMPLETION`` regression the old
stand-in had), the extracted :class:`AgentLoop` (global dedup + budget), the
single-sourced ``priority_score``, and the deterministic
``build_causal_graph`` + its ``## Root Cause Summary`` rendering. "Fake the
engine": no model, in-memory sources; one real ``crashed.log`` end-to-end.
"""

from __future__ import annotations

import itertools
import json
import os
import shutil
from datetime import datetime
from types import SimpleNamespace

from logbuster.analysis import (AnalysisResult, Confidence, Finding,
                                FindingKind, FindingStatus, FileMeta,
                                InMemoryEpisodicMemory, ReportStats, Target,
                                build_causal_graph, render_report)
from logbuster.clustering.template import Template
from logbuster.enrichment.llm import CallableLLMClient
from logbuster.enrichment.schema import (Enrichment, EnrichmentStatus,
                                         SemanticCategory)
from logbuster.orchestration import (AgentLoop, OpLog, Pipeline, Seeder,
                                     load_config, priority_score,
                                     target_identity)
from logbuster.schema import Event, Severity

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "innovus")


# --- builders --------------------------------------------------------

def _ev(ln, sev=Severity.ERROR, body="boom", *, stage="place", tid=2,
        mid=None):
    return Event(line_no=ln, line_span=(ln, ln), raw_text=body,
                 tool="innovus", tool_version="21.1",
                 parser_name="InnovusParser", parser_confidence=1.0,
                 timestamp=None, severity=sev, severity_raw=sev.value,
                 message_id=mid, stage=stage, command_context=None,
                 body=body, template_id=tid)


def _tmpl(tid, *, sev="ERROR", count=5, stage="place", first=50,
          hivol=False, err=True, mid=None):
    t = Template(template_id=tid, tool="innovus", template_str=f"t{tid}")
    t.event_count = count
    t.severity_distribution = {sev: count}
    t.stage_distribution = {stage: count}
    t.first_line, t.last_line = first, first + 4
    t.is_error_template = err
    t.is_high_volume = hivol
    if mid:
        t.message_id_distribution = {mid: count}
    return t


def _enr(tid, *, sev="ERROR", rci=False):
    return Enrichment(tid, EnrichmentStatus.OK, sev,
                      SemanticCategory.CONNECTIVITY_ISSUE, "d", rci,
                      "m", "v1", datetime.now())


def _cfg_ns(cap=25):
    return SimpleNamespace(budget=SimpleNamespace(seed_targets_max=cap))


def _src(events, templates, enrichments=None, **kw):
    kw.setdefault("file_path", "run.log")
    kw.setdefault("tool", "innovus")
    return InMemoryEpisodicMemory(events, templates, enrichments or [], **kw)


def _F(fid, *, kind=FindingKind.GENERIC_ISSUE, stage="place", sev="ERROR",
       conf=Confidence.LOW, line=None, evidence=None, trig=None,
       rel_t=None, title=None):
    return Finding(
        finding_id=fid, kind=kind, prompt_version="v1", model_name="m",
        created_at=datetime.now(), triggered_by_finding_id=trig,
        title=title or f"title {fid}", summary="s",
        hypothesis="a sufficiently long hypothesis here",
        suggested_actions=["x"], confidence=conf, self_confidence="low",
        evidence_event_lines=evidence or [],
        related_template_ids=rel_t or [], stage=stage, severity=sev,
        line_range=((line, line) if line else None))


# --- target_identity / dedup ----------------------------------------

def test_identity_excludes_trigger_and_separates_on_line():
    a = Target(kind=FindingKind.GENERIC_ISSUE, primary_template_id=7)
    b = Target(kind=FindingKind.GENERIC_ISSUE, primary_template_id=7,
               triggered_by_finding_id="F-001")          # different parent
    assert target_identity(a) == target_identity(b)      # same investigation
    c = Target(kind=FindingKind.GENERIC_ISSUE, primary_template_id=7,
               line_no=42)
    assert target_identity(a) != target_identity(c)
    m1 = Target(kind=FindingKind.MISSING_COMPLETION)
    m2 = Target(kind=FindingKind.MISSING_COMPLETION)
    assert target_identity(m1) == target_identity(m2)    # collapses to one


# --- priority_score --------------------------------------------------

def test_priority_score_is_causal_and_deterministic():
    fatal = priority_score(kind=FindingKind.FATAL_EVENT, severity="FATAL",
                           confidence_rank=0, line_no=None, total_lines=0)
    generic = priority_score(kind=FindingKind.GENERIC_ISSUE,
                             severity="ERROR", confidence_rank=3,
                             line_no=None, total_lines=0)
    assert fatal > generic                               # kind dominates
    early = priority_score(kind=FindingKind.ERROR_CASCADE, severity="ERROR",
                           confidence_rank=1, line_no=10, total_lines=1000)
    late = priority_score(kind=FindingKind.ERROR_CASCADE, severity="ERROR",
                          confidence_rank=1, line_no=900, total_lines=1000)
    assert early > late                                  # upstream ranks up
    a = priority_score(kind=FindingKind.GENERIC_ISSUE, severity="ERROR",
                       confidence_rank=2, line_no=5, total_lines=100)
    assert a == priority_score(kind=FindingKind.GENERIC_ISSUE,
                               severity="ERROR", confidence_rank=2,
                               line_no=5, total_lines=100)
    assert isinstance(a, float) and round(a, 4) == a     # byte-stable


# --- Seeder ----------------------------------------------------------

def test_seeder_fatal_first_collapses_cascade_and_repeated():
    events = [
        _ev(10, Severity.INFO, stage="place", tid=1),
        _ev(40, Severity.ERROR, stage="place", tid=2),       # trigger @ place
        _ev(41, Severity.ERROR, stage="place", tid=2),       # downstream dup
        _ev(42, Severity.ERROR, stage="place", tid=2),       # downstream dup
        _ev(70, Severity.ERROR, stage="place", tid=4),       # repeated (hivol)
        _ev(99, Severity.FATAL, stage="route", tid=3),
        _ev(120, Severity.INFO, "run completed successfully",
            stage="route", tid=1),
    ]
    templates = [
        _tmpl(1, sev="INFO", err=False, stage="place", first=10),
        _tmpl(2, sev="ERROR", count=3, stage="place", first=40),
        _tmpl(3, sev="FATAL", count=1, stage="route", first=99),
        _tmpl(4, sev="ERROR", count=50, stage="place", first=70,
              hivol=True),
    ]
    src = _src(events, templates,
               [_enr(2), _enr(3, sev="FATAL"), _enr(4)])
    seeds = Seeder(src, _cfg_ns()).seed()
    assert seeds[0].kind is FindingKind.FATAL_EVENT       # FATAL ranks first
    # the 3 duplicate tid-2 events collapse to ONE cascade target (Tier C
    # takes the earliest severe per stage, never one-per-duplicate).
    casc = [s for s in seeds if s.kind is FindingKind.ERROR_CASCADE]
    assert len(casc) == 1 and casc[0].primary_template_id == 2
    assert any(s.kind is FindingKind.REPEATED_ERROR        # tid 4, hivol
               and s.primary_template_id == 4 for s in seeds)
    # completion marker present → no MISSING_COMPLETION.
    assert not any(s.kind is FindingKind.MISSING_COMPLETION for s in seeds)
    assert seeds == Seeder(src, _cfg_ns()).seed()         # deterministic


def test_seeder_missing_completion_without_stage_rollup():
    # The latent-bug regression: a crashed tail, NO ``stages`` rollup
    # (production reality) — the old stand-in produced no MISSING_COMPLETION.
    events = [
        _ev(10, Severity.INFO, "place_design", stage="place", tid=1),
        _ev(80, Severity.ERROR, "net unplaced", stage="place", tid=2),
        _ev(99, Severity.FATAL, "out of memory", stage="place", tid=3),
    ]
    templates = [_tmpl(1, sev="INFO", err=False), _tmpl(2),
                 _tmpl(3, sev="FATAL", count=1, first=99)]
    src = _src(events, templates, [_enr(2), _enr(3, sev="FATAL")],
               stages=[])                                  # rollup empty
    assert src.stages_missing_completion() == []
    seeds = Seeder(src, _cfg_ns()).seed()
    assert any(s.kind is FindingKind.MISSING_COMPLETION for s in seeds)
    assert any(s.kind is FindingKind.FATAL_EVENT for s in seeds)


def test_seeder_truncation_keeps_causal_drops_generic_tail():
    events = [_ev(99, Severity.FATAL, stage="place", tid=1),
              _ev(120, Severity.INFO, "completed", stage="place", tid=9)]
    events += [_ev(200 + i, Severity.ERROR, stage="route", tid=10 + i)
               for i in range(6)]
    templates = [_tmpl(1, sev="FATAL", count=1, stage="place", first=99)]
    templates += [_tmpl(10 + i, sev="ERROR", count=2, stage="route",
                        first=200 + i) for i in range(6)]
    src = _src(events, templates, [_enr(1, sev="FATAL")])
    seeds = Seeder(src, _cfg_ns(cap=2)).seed()
    assert len(seeds) == 2
    assert seeds[0].kind is FindingKind.FATAL_EVENT
    assert all(s.kind is not FindingKind.GENERIC_ISSUE for s in seeds)


# --- AgentLoop -------------------------------------------------------

class _Layer:
    """Scriptable stand-in for ``AnalysisLayer`` — control flow only."""

    def __init__(self, *, followups=None, raise_on=0):
        self.halted = False
        self._n = 0
        self._followups = followups or {}
        self._raise_on = raise_on

    def analyze(self, t):
        self._n += 1
        if self._raise_on and self._n == self._raise_on:
            self.halted = True
            return AnalysisResult(FindingStatus.FAILED, t,
                                  reason="unreachable")
        f = _F(f"F-{self._n:03d}")
        return AnalysisResult(FindingStatus.OK, t, f,
                              self._followups.get(self._n, []))


def _seed(i):
    return Target(kind=FindingKind.GENERIC_ISSUE, primary_template_id=i)


def _loop(layer, seeds, **kw):
    kw.setdefault("prompt_hash_fn", lambda t: f"h{id(t)}")
    return AgentLoop(layer, **kw).run(seeds)


def test_agentloop_budget_stops_and_preserves_remainder():
    out = _loop(_Layer(), [_seed(i) for i in range(5)], max_findings=2)
    assert out.findings_ok == 2 and out.stopped_reason == "budget"
    assert len(out.remaining) == 3


def test_agentloop_halt_preserves_remainder():
    out = _loop(_Layer(raise_on=2), [_seed(i) for i in range(4)])
    assert out.halted and out.stopped_reason == "halted"
    assert len(out.remaining) >= 1                        # not all drained


def test_agentloop_dedupes_followups_globally():
    # Finding #1 spawns a followup whose identity equals seed #2 (same
    # template id) — it must not be investigated twice.
    dup = Target(kind=FindingKind.GENERIC_ISSUE, primary_template_id=1,
                 triggered_by_finding_id="F-001")
    layer = _Layer(followups={1: [dup]})
    out = _loop(layer, [_seed(0), _seed(1)])
    ids = [target_identity(r.target) for r in out.results]
    assert len(ids) == len(set(ids))                      # no re-investigation


class _Cache:
    def __init__(self, hit_for, force_off=True):
        self._hit_for = hit_for
        self.force_off = force_off
        self.put = []

    def get_finding_cache(self, ph, pv, force=False):
        if force and self.force_off:
            return None
        return _F("F-CACHED") if ph in self._hit_for else None

    def put_finding_cache(self, ph, f):
        self.put.append(ph)


def test_agentloop_cache_hit_no_followups_and_force_bypass():
    # A cache hit short-circuits before analyze, so it can never fan out
    # (the §5.2 "cache hit ⇒ no follow-ups" guarantee).
    layer = _Layer(followups={1: [_seed(99)]})
    cache = _Cache(hit_for={"h-0"})
    hits = []
    out = AgentLoop(layer, finding_cache=cache,
                    prompt_hash_fn=lambda t: f"h-{t.primary_template_id}",
                    on_cache_hit=lambda t, ph: hits.append(ph),
                    ).run([_seed(0)])
    assert out.cache_hits == 1 and out.findings_ok == 1
    assert hits == ["h-0"] and len(out.results) == 1       # no analyze/fanout
    forced = AgentLoop(layer, finding_cache=cache, force=True,
                       prompt_hash_fn=lambda t: f"h-{t.primary_template_id}",
                       ).run([_seed(0)])
    assert forced.cache_hits == 0                          # --force bypass


# --- causal graph ----------------------------------------------------

SO = {"place": 0, "route": 1}


def test_causal_followup_chain():
    fs = [_F("F-001", kind=FindingKind.FATAL_EVENT, stage="place",
             sev="FATAL", line=10),
          _F("F-003", stage="route", line=50, trig="F-001"),
          _F("F-007", stage="route", line=60, trig="F-003")]
    g = build_causal_graph(fs, SO)
    assert len(g.chains) == 1
    c = g.chains[0]
    assert c.root_finding_id == "F-001"
    assert c.ordered_finding_ids == ("F-001", "F-003", "F-007")
    assert c.symptom_count == 2 and not c.weak
    assert g.backref["F-003"] == "F-001"


def test_causal_missing_completion_is_never_root():
    fs = [_F("F-001", kind=FindingKind.MISSING_COMPLETION, stage="place",
             sev="UNKNOWN"),
          _F("F-002", kind=FindingKind.ERROR_CASCADE, stage="place",
             sev="ERROR", line=50)]
    g = build_causal_graph(fs, SO)
    roles = {n.finding_id: n.role for n in g.nodes}
    assert roles["F-001"] == "symptom"                     # never crowned
    assert g.chains[0].root_finding_id == "F-002"


def test_causal_dedupes_near_duplicates():
    fs = [_F("F-001", evidence=[10, 11, 12, 13]),
          _F("F-002", evidence=[10, 11, 12, 99])]           # jaccard 0.6
    g = build_causal_graph(fs, SO)
    assert g.duplicate_of == {"F-002": "F-001"}
    assert len(g.nodes) == 1
    assert g.nodes[0].member_finding_ids == ("F-001", "F-002")


def test_causal_independent_and_order_independent():
    fs = [_F("F-001", kind=FindingKind.FATAL_EVENT, stage="place",
             sev="FATAL", line=10),
          _F("F-003", stage="route", line=50, trig="F-001"),     # chained
          _F("F-009", stage="cts", sev="WARN",
             kind=FindingKind.GENERIC_ISSUE)]                     # isolated
    base = build_causal_graph(fs, SO)
    for perm in itertools.permutations(fs):
        assert build_causal_graph(list(perm), SO) == base   # order-free
    roles = {n.finding_id: n.role for n in base.nodes}
    assert roles["F-009"] == "independent"
    assert roles["F-001"] == "root" and roles["F-003"] == "symptom"


def test_causal_weak_temporal_is_hedged_in_report():
    fs = [_F("F-001", stage="place", sev="WARN",
             kind=FindingKind.GENERIC_ISSUE, line=10),
          _F("F-002", stage="place", sev="WARN",
             kind=FindingKind.GENERIC_ISSUE, line=80)]
    meta = FileMeta(file_path="x", stages_detected=["place"])
    out = render_report(fs, meta, ReportStats())
    assert "Likely root cause (weak temporal link)" in out
    assert "likely related to F-001" in out
    assert "downstream of" not in out                       # never asserted


def test_root_cause_section_placement_and_backref():
    fs = [_F("F-001", kind=FindingKind.FATAL_EVENT, stage="place",
             sev="FATAL", line=10, title="placement OOM"),
          _F("F-003", stage="route", line=50, trig="F-001")]
    meta = FileMeta(file_path="x", stages_detected=["place", "route"])
    out = render_report(fs, meta, ReportStats())
    assert (out.index("## Summary") < out.index("## Root Cause Summary")
            < out.index("## Tentative Findings"))
    assert "Probable root cause: F-001 — placement OOM" in out
    assert "F-001 → F-003" in out
    assert "*(downstream of F-001 — see Root Cause Summary)*" in out


# --- regression: the real Innovus place.log RCA failure --------------
# A run with several *independent* severe errors that never completed used
# to be reported as one bogus chain whose "root cause" was whichever error
# got the lowest finding id (a trivial IMPLF-213 mask warning), burying the
# real IMPIMEX-4022 integrity error as its "downstream symptom".

_RSO = {"init": 0}


def test_missing_completion_attaches_to_single_earliest_severe_root():
    # Exact topology of the real place.log: a benign beta-feature WARN is
    # the earliest line in the stage, several *independent* severe errors
    # follow, and the run never completes. The old graph let the WARN (or,
    # via the id tiebreak, a trivial mask error) become "the root cause"
    # and folded the genuine IMPIMEX-4022 error in as its "symptom".
    fs = [
        _F("F-002", kind=FindingKind.FIRST_STAGE_WARNING, stage="init",
           sev="WARN", line=29),                    # earliest, but benign
        _F("F-007", kind=FindingKind.GENERIC_ISSUE, stage="init",
           sev="ERROR", line=61),                   # the real root cause
        _F("F-004", kind=FindingKind.GENERIC_ISSUE, stage="init",
           sev="ERROR", line=102),                  # lower id — old bug bait
        _F("F-005", kind=FindingKind.GENERIC_ISSUE, stage="init",
           sev="ERROR", line=330),
        _F("F-001", kind=FindingKind.MISSING_COMPLETION, stage="init",
           sev="UNKNOWN", line=590),
    ]
    g = build_causal_graph(fs, _RSO)
    # one chain, rooted at the earliest *severe* finding — not the WARN,
    # not the low-id mask error.
    assert {c.root_finding_id for c in g.chains} == {"F-007"}
    roles = {n.finding_id: n.role for n in g.nodes}
    assert roles["F-007"] == "root"
    assert roles["F-001"] == "symptom"               # MC is never crowned
    # the benign WARN and the *other* independent errors are NOT dragged
    # in as downstream symptoms of F-007.
    assert roles["F-002"] == "independent"
    assert roles["F-004"] == "independent"
    assert roles["F-005"] == "independent"
    assert not ({"F-002", "F-004", "F-005"} & set(g.backref))
    # order-independent (the bug was order/id sensitive).
    for perm in itertools.permutations(fs):
        assert build_causal_graph(list(perm), _RSO) == g


def test_shared_context_templates_do_not_merge_distinct_incidents():
    # The exact DB shape from the real run: a benign mask error (F-004) and
    # the genuine IMPIMEX-4022 integrity error (F-007) share the noisy §4.2
    # *context* templates but cite disjoint evidence lines. They are NOT the
    # same incident; the integrity error must not be absorbed as a dup, and
    # the run-never-completed (F-001) must blame the earliest severe error.
    NOISY = [10001016, 10001029, 10001030, 10001034, 10001037]
    fs = [
        _F("F-001", kind=FindingKind.MISSING_COMPLETION, stage="init",
           sev="UNKNOWN", line=593, evidence=[593, 596], rel_t=NOISY),
        _F("F-004", kind=FindingKind.GENERIC_ISSUE, stage="init",
           sev="ERROR", line=102, evidence=[102, 110, 120, 138],
           rel_t=NOISY),                                  # benign mask
        _F("F-007", kind=FindingKind.GENERIC_ISSUE, stage="init",
           sev="ERROR", line=61, evidence=[61, 66, 85],
           rel_t=[10000998] + NOISY[:4] + [10001033]),    # IMPIMEX-4022
        _F("F-005", kind=FindingKind.GENERIC_ISSUE, stage="init",
           sev="ERROR", line=330, evidence=[330, 357, 374], rel_t=NOISY),
    ]
    g = build_causal_graph(fs, _RSO)
    assert g.duplicate_of == {}                           # nothing merged
    assert {c.root_finding_id for c in g.chains} == {"F-007"}
    roles = {n.finding_id: n.role for n in g.nodes}
    assert roles["F-007"] == "root" and roles["F-001"] == "symptom"
    assert roles["F-004"] == "independent"                # not absorbed
    assert roles["F-005"] == "independent"


def test_weak_temporal_never_makes_a_warn_cause_an_error():
    fs = [_F("W", kind=FindingKind.FIRST_STAGE_WARNING, stage="init",
             sev="WARN", line=29),                   # appears first
          _F("E", kind=FindingKind.GENERIC_ISSUE, stage="init",
             sev="ERROR", line=61)]
    g = build_causal_graph(fs, _RSO)
    pairs = {(e.src_finding_id, e.dst_finding_id) for e in g.edges}
    assert ("W", "E") not in pairs                   # severity not inverted
    roles = {n.finding_id: n.role for n in g.nodes}
    assert roles["W"] == "independent"
    assert roles["E"] == "independent"


def test_root_cause_symptom_list_matches_count_with_absorbed_dupes():
    fs = [_F("F-001", kind=FindingKind.FATAL_EVENT, stage="place",
             sev="FATAL", line=10, evidence=[10, 11, 12, 13]),
          _F("F-002", kind=FindingKind.FATAL_EVENT, stage="place",
             sev="FATAL", line=10, evidence=[10, 11, 12, 99]),  # ~dup F-001
          _F("F-003", stage="route", line=50, trig="F-001")]    # true symptom
    meta = FileMeta(file_path="x", stages_detected=["place", "route"])
    out = render_report(fs, meta, ReportStats())
    # the absorbed near-dup must not be listed as a phantom extra symptom.
    assert "**Downstream symptoms:** 1 (F-003)" in out


def test_empty_findings_section_is_stable():
    meta = FileMeta(file_path="x", stages_detected=["place"])
    out = render_report([], meta, ReportStats())
    assert "## Root Cause Summary" in out
    assert "No causal chains detected" in out


# --- real crashed.log end-to-end ------------------------------------

def _enrich_fn(system, user):
    import re
    ids = sorted(set(int(x) for x in re.findall(r"(\d+)", user))) or [1]
    return json.dumps([{"id": i, "severity": "ERROR",
                        "category": "resource_error",
                        "description": "deterministic fake.",
                        "root_cause_indicator": False} for i in ids])


def _analysis_fn():
    c = itertools.count(1)                      # fresh per run (determinism)

    def fn(system, user):
        n = next(c)
        return json.dumps({
            "title": f"Finding {n}", "summary": f"Summary {n}.",
            "hypothesis": f"Distinct hypothesis {n} for this target here.",
            "suggested_actions": ["inspect"], "kb_references": [],
            "self_confidence": "low", "alternatives": [],
            "evidence_event_lines": []})
    return fn


def _runcfg(tmp_path):
    return load_config({"storage": {"root": str(tmp_path / "state")}},
                       cwd_dir=str(tmp_path),
                       user_path=str(tmp_path / "nope.toml"))


def _run(tmp_path, log):
    cfg = _runcfg(tmp_path)
    return Pipeline(log, cfg, OpLog(cfg.logging), allow_no_llm=True,
                    enrich_client=CallableLLMClient(_enrich_fn),
                    analysis_client=CallableLLMClient(_analysis_fn())).run()


def test_crashed_log_seeds_missing_completion_and_is_deterministic(tmp_path):
    log = str(tmp_path / "crashed.log")
    shutil.copy(os.path.join(FIX, "crashed.log"), log)
    r1 = _run(tmp_path, log)
    assert r1.report_path and os.path.exists(r1.report_path)
    body1 = open(r1.report_path, encoding="utf-8").read()
    assert "## Root Cause Summary" in body1

    # The seeder, on the real crashed log (no stages rollup), now produces
    # both a FATAL_EVENT and a MISSING_COMPLETION — the latent-bug fix.
    from logbuster.storage import EpisodicDAO
    cfg = _runcfg(tmp_path)
    dao = EpisodicDAO.open_or_create(log, cfg.storage)
    try:
        kinds = {s.kind for s in Seeder(dao, cfg).seed()}
    finally:
        dao.close()
    assert FindingKind.FATAL_EVENT in kinds
    assert FindingKind.MISSING_COMPLETION in kinds

    # A *clean* re-run (drop the .db AND the procedural caches under the
    # storage root — a cache hit is intentionally follow-up-free, so a
    # cache-served re-run legitimately has a different finding tree).
    os.remove(log + ".db")
    shutil.rmtree(tmp_path / "state")
    body2 = open(_run(tmp_path, log).report_path, encoding="utf-8").read()

    # Byte-deterministic across clean runs once the only wall-clock-volatile
    # line (the report's Run date, set at DB-creation time) is normalised —
    # the renderer itself is a pure function of the findings.
    def _norm(s):
        return "\n".join(ln for ln in s.splitlines()
                         if not ln.startswith("**Run date:**"))

    assert _norm(body1) == _norm(body2)
