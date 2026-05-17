"""Enrichment layer — enrichment_design.md §3-§14.

The LLM is injected (a scripted in-process client), so the whole suite runs
with no model present — the same "fake the engine" stance the clustering
tests take with the ``Boom`` miner.
"""

import json
import time

import pytest

from logbuster.clustering.template import Template
from logbuster.enrichment import (
    CallableLLMClient,
    EnrichmentCache,
    EnrichmentConfig,
    EnrichmentLayer,
    EnrichmentStatus,
    LLMClient,
    LLMTimeout,
    LLMUnreachable,
    SchemaError,
    SemanticCategory,
    cache_key,
    triage,
    validate_enrichment,
)
from logbuster.enrichment.prompt import (
    PROMPT_VERSION,
    STRICT_PREFIX,
    build_system_prompt,
    build_user_prompt,
)
from logbuster.enrichment.schema import DESCRIPTION_MAX, Enrichment
from logbuster.enrichment.validation import strip_wrappers, validate_response


# --- helpers ---------------------------------------------------------

def _tmpl(tid, *, sev="ERROR", count=50, tool="innovus",
          text="Net <NET> has DRC violation on <LIBCELL>"):
    t = Template(template_id=tid, tool=tool, template_str=text)
    t.event_count = count
    t.severity_distribution = {sev: count}
    t.is_high_volume = count > 1000
    return t


def _obj(tid, *, severity="ERROR", category="drc_violation",
         description="A net violates a DRC during routing.", rci=False):
    return {"id": tid, "severity": severity, "category": category,
            "description": description, "root_cause_indicator": rci}


def _resp(ids, **over):
    return json.dumps([_obj(i, **over) for i in ids])


class Scripted(LLMClient):
    """Pops one scripted reply per call. A reply may be a str, an Exception
    to raise, or a ``(system, user) -> str`` callable."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, system, user):
        self.calls.append(user)
        r = self.replies.pop(0) if self.replies else _resp([])
        if isinstance(r, BaseException):
            raise r
        return r(system, user) if callable(r) else r


def _cfg(tmp_path, **kw):
    c = EnrichmentConfig(cache_path=str(tmp_path))
    for k, v in kw.items():
        setattr(c, k, v)
    return c


# --- §3 schema invariants -------------------------------------------

def test_validate_ok_requires_all_fields():
    e = Enrichment(1, EnrichmentStatus.OK, "ERROR",
                   SemanticCategory.DRC_VIOLATION, "desc", False)
    validate_enrichment(e)                      # fine
    e.semantic_category = None
    with pytest.raises(SchemaError):
        validate_enrichment(e)


def test_validate_ok_rejects_bad_severity_and_long_desc():
    bad = Enrichment(1, EnrichmentStatus.OK, "NOPE",
                     SemanticCategory.DRC_VIOLATION, "d", True)
    with pytest.raises(SchemaError):
        validate_enrichment(bad)
    longd = Enrichment(1, EnrichmentStatus.OK, "INFO",
                        SemanticCategory.PROGRESS, "x" * 201, False)
    with pytest.raises(SchemaError):
        validate_enrichment(longd)


def test_validate_skipped_and_failed_invariants():
    sk = Enrichment(1, EnrichmentStatus.SKIPPED)
    validate_enrichment(sk)
    sk.failure_reason = "x"                      # SKIPPED carries none
    with pytest.raises(SchemaError):
        validate_enrichment(sk)
    fa = Enrichment(1, EnrichmentStatus.FAILED)
    with pytest.raises(SchemaError):             # FAILED needs a reason
        validate_enrichment(fa)
    fa.failure_reason = "boom"
    validate_enrichment(fa)
    fa.description = "leak"                       # fields must stay null
    with pytest.raises(SchemaError):
        validate_enrichment(fa)


# --- §4 triage -------------------------------------------------------

def test_triage_always_enrich_rules():
    cfg = EnrichmentConfig()
    assert triage(_tmpl(1, sev="ERROR"), cfg)[0] is True
    assert triage(_tmpl(2, sev="FATAL"), cfg)[0] is True
    assert triage(_tmpl(3, sev="WARN", count=10), cfg) == (True, "warn-volume")
    assert triage(_tmpl(4, sev="INFO", count=5000), cfg)[1] == "high-volume"


def test_triage_skip_rules():
    cfg = EnrichmentConfig()
    assert triage(_tmpl(1, sev="INFO", count=3), cfg) == (
        False, "low-severity-low-volume")
    assert triage(_tmpl(2, sev="WARN", count=3), cfg) == (
        False, "warn-low-volume")
    assert triage(_tmpl(3, sev="INFO", count=1, text="hi"), cfg) == (
        False, "short-template")


def test_triage_always_enrich_beats_skip_order():
    # A short ERROR template: §4.1 fires before the §4.2 short-template skip.
    cfg = EnrichmentConfig()
    assert triage(_tmpl(1, sev="ERROR", count=1, text="x"), cfg) == (
        True, "severity-error")


def test_triage_tag_skip_and_kb_hook():
    cfg = EnrichmentConfig()
    t = _tmpl(1, sev="INFO", count=2)
    t.tags = {"banner"}
    assert triage(t, cfg) == (False, "tagged-noise")
    # KB hook: a low-volume INFO whose message_id is unknown is enriched.
    t2 = _tmpl(2, sev="INFO", count=2)
    t2.message_id_distribution = {"ENCSP-9999": 2}
    assert triage(t2, cfg, kb_known_message_ids=set()) == (True, "kb-unknown")


def test_triage_overrides():
    t = _tmpl(1, sev="ERROR")
    assert triage(t, EnrichmentConfig(enrich_none=True)) == (
        False, "enrich-none")
    skipper = _tmpl(2, sev="INFO", count=1)
    assert triage(skipper, EnrichmentConfig(enrich_all=True)) == (
        True, "enrich-all")


# --- §6 prompt -------------------------------------------------------

def test_prompt_lists_enums_and_is_versioned():
    sys = build_system_prompt()
    assert "drc_violation" in sys and "FATAL" in sys
    assert "JSON array" in sys
    assert PROMPT_VERSION == "v1"
    u = build_user_prompt("innovus", [_tmpl(77, text="Net <NET> floating")])
    assert "innovus" in u and '"id": 77' in u and "Net <NET> floating" in u


# --- §7 validation ---------------------------------------------------

def test_strip_wrappers_handles_fences_and_prose():
    assert strip_wrappers('```json\n[{"a":1}]\n```') == '[{"a":1}]'
    assert strip_wrappers('Sure! [1,2,3] hope that helps') == '[1,2,3]'


def test_validate_response_outcomes():
    ids = [1, 2]
    good = validate_response(_resp(ids), ids)
    assert set(good.good) == {1, 2} and not good.bad and not good.whole_fail

    assert validate_response("not json", ids).whole_fail.startswith(
        "json-parse")
    assert validate_response("{}", ids).whole_fail == "not-an-array"
    assert validate_response("", ids).whole_fail == "empty-response"
    assert validate_response(_resp([1]), ids).whole_fail.startswith(
        "count-mismatch")

    bad_cat = json.dumps([_obj(1), _obj(2, category="nope")])
    r = validate_response(bad_cat, ids)
    assert 1 in r.good and r.bad[2].startswith("bad-category")


def test_validate_response_truncates_long_description():
    ids = [1]
    r = validate_response(_resp(ids, description="x" * 500), ids)
    assert len(r.good[1]["description"]) == DESCRIPTION_MAX


# --- §5 batching + happy path ---------------------------------------

def test_enrich_happy_path_one_record_per_template_ordered(tmp_path):
    ts = [_tmpl(30), _tmpl(10), _tmpl(20)]
    client = Scripted(lambda s, u: _resp(
        [json.loads(ln.strip().rstrip(","))["id"]
         for ln in u.splitlines() if ln.strip().startswith('{"id"')]))
    recs = EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)
    assert [r.template_id for r in recs] == [10, 20, 30]   # id-ordered
    assert all(r.status is EnrichmentStatus.OK for r in recs)
    for r in recs:
        validate_enrichment(r)


def test_batching_groups_by_tool(tmp_path):
    ts = [_tmpl(1, tool="innovus"), _tmpl(2, tool="generic")]
    seen_tools = []

    def fake(s, u):
        seen_tools.append("innovus" if "Tool: innovus" in u else "generic")
        ids = [json.loads(ln.strip().rstrip(","))["id"]
               for ln in u.splitlines() if ln.strip().startswith('{"id"')]
        return _resp(ids)

    EnrichmentLayer(_cfg(tmp_path), Scripted(fake, fake)).enrich(ts)
    assert sorted(seen_tools) == ["generic", "innovus"]   # never mixed


def test_partial_failure_individual_retry(tmp_path):
    ts = [_tmpl(1), _tmpl(2)]
    # First batch: id 2 has a bad category → individual retry → good.
    client = Scripted(
        json.dumps([_obj(1), _obj(2, category="bogus")]),
        _resp([2]),
    )
    recs = {r.template_id: r for r in
            EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)}
    assert recs[1].status is EnrichmentStatus.OK
    assert recs[2].status is EnrichmentStatus.OK
    assert len(client.calls) == 2


def test_partial_failure_then_failed(tmp_path):
    ts = [_tmpl(1), _tmpl(2)]
    client = Scripted(
        json.dumps([_obj(1), _obj(2, severity="WUT")]),
        json.dumps([_obj(2, severity="STILLBAD")]),
    )
    recs = {r.template_id: r for r in
            EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)}
    assert recs[1].status is EnrichmentStatus.OK
    assert recs[2].status is EnrichmentStatus.FAILED
    assert "individual retry failed" in recs[2].failure_reason


# --- §5.4 whole-batch degradation -----------------------------------

def test_whole_batch_invalid_json_degrades_to_failed(tmp_path):
    ts = [_tmpl(1), _tmpl(2)]
    client = Scripted("garbage", "still garbage", "nope", "nope", "nope")
    recs = EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)
    assert all(r.status is EnrichmentStatus.FAILED for r in recs)
    assert any(STRICT_PREFIX in c for c in client.calls)   # stricter retry
    assert all("whole-batch invalid" in r.failure_reason for r in recs)


def test_whole_batch_recovers_on_stricter_retry(tmp_path):
    ts = [_tmpl(1), _tmpl(2)]
    client = Scripted("preamble, no json here", _resp([1, 2]))
    recs = EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)
    assert all(r.status is EnrichmentStatus.OK for r in recs)
    assert STRICT_PREFIX in client.calls[1]


def test_count_mismatch_triggers_retry(tmp_path):
    ts = [_tmpl(1), _tmpl(2)]
    client = Scripted(_resp([1]), _resp([1, 2]))   # 1 obj for a 2-batch
    recs = EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)
    assert all(r.status is EnrichmentStatus.OK for r in recs)


# --- §10 failure modes ----------------------------------------------

def test_service_unreachable_degrades_whole_layer(tmp_path):
    ts = [_tmpl(1), _tmpl(2)]
    client = Scripted(LLMUnreachable("connection refused"))
    layer = EnrichmentLayer(_cfg(tmp_path), client)
    recs = layer.enrich(ts)                       # must NOT raise
    assert all(r.status is EnrichmentStatus.SKIPPED for r in recs)
    assert any("service unavailable" in a for a in layer.audit)


def test_timeout_splits_then_fails(tmp_path):
    ts = [_tmpl(i) for i in (1, 2, 3, 4)]
    client = Scripted(*([LLMTimeout("slow")] * 12))
    recs = EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)
    assert all(r.status is EnrichmentStatus.FAILED for r in recs)
    assert all("llm-timeout" in r.failure_reason for r in recs)


def test_schema_violation_individual_retry_then_failed(tmp_path):
    ts = [_tmpl(1)]
    client = Scripted(json.dumps([_obj(1, category="invent")]),
                       json.dumps([_obj(1, category="invent2")]))
    [r] = EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)
    assert r.status is EnrichmentStatus.FAILED


def test_over_length_description_is_not_a_failure(tmp_path):
    ts = [_tmpl(1)]
    client = Scripted(_resp([1], description="z" * 400))
    [r] = EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)
    assert r.status is EnrichmentStatus.OK
    assert len(r.description) == DESCRIPTION_MAX


def test_empty_response_degrades(tmp_path):
    ts = [_tmpl(1)]
    client = Scripted("", "", "")
    [r] = EnrichmentLayer(_cfg(tmp_path), client).enrich(ts)
    assert r.status is EnrichmentStatus.FAILED


def test_corrupt_cache_file_is_ignored_not_fatal(tmp_path):
    (tmp_path / "qwen2.5_7b-instruct.sqlite").write_text("not a database")
    ts = [_tmpl(1)]
    layer = EnrichmentLayer(_cfg(tmp_path), Scripted(_resp([1])))
    [r] = layer.enrich(ts)
    assert r.status is EnrichmentStatus.OK         # ran without the cache
    assert any("cache disabled" in a for a in layer.audit)


# --- §8 caching ------------------------------------------------------

def test_cache_hit_skips_llm_on_second_run(tmp_path):
    ts = [_tmpl(1), _tmpl(2)]
    cfg = _cfg(tmp_path)
    EnrichmentLayer(cfg, Scripted(_resp([1, 2]))).enrich(ts)

    class NoCall(LLMClient):
        def complete(self, s, u):
            raise AssertionError("LLM must not be called on a cached run")

    layer2 = EnrichmentLayer(cfg, NoCall())
    recs = layer2.enrich([_tmpl(1), _tmpl(2)])
    assert all(r.status is EnrichmentStatus.CACHED for r in recs)
    assert all(r.cache_hit for r in recs)
    assert any("hits=2" in a for a in layer2.audit)


def test_cache_key_separates_model_prompt_tool():
    base = cache_key("T", "m1", "v1", "innovus")
    assert base != cache_key("T", "m2", "v1", "innovus")
    assert base != cache_key("T", "m1", "v2", "innovus")
    assert base != cache_key("T", "m1", "v1", "generic")


def test_changing_model_misses_cache(tmp_path):
    ts = [_tmpl(1)]
    EnrichmentLayer(_cfg(tmp_path), Scripted(_resp([1]))).enrich(ts)
    cfg2 = _cfg(tmp_path)
    cfg2.llm.model_name = "llama3.2:3b"
    [r] = EnrichmentLayer(cfg2, Scripted(_resp([1]))).enrich([_tmpl(1)])
    assert r.status is EnrichmentStatus.OK and not r.cache_hit


def test_cache_clear(tmp_path):
    EnrichmentLayer(_cfg(tmp_path), Scripted(_resp([1]))).enrich([_tmpl(1)])
    assert EnrichmentCache.clear(str(tmp_path)) == 1
    [r] = EnrichmentLayer(_cfg(tmp_path),
                          Scripted(_resp([1]))).enrich([_tmpl(1)])
    assert r.status is EnrichmentStatus.OK and not r.cache_hit


# --- §4.4 overrides + §11 backfill ----------------------------------

def test_enrich_none_skips_everything_without_touching_model(tmp_path):
    class NoCall(LLMClient):
        def complete(self, s, u):
            raise AssertionError("model touched under --enrich-none")

    recs = EnrichmentLayer(_cfg(tmp_path, enrich_none=True),
                           NoCall()).enrich([_tmpl(1, sev="ERROR")])
    assert recs[0].status is EnrichmentStatus.SKIPPED


def test_enrich_all_overrides_triage(tmp_path):
    skipper = _tmpl(1, sev="INFO", count=1)        # normally skipped
    [r] = EnrichmentLayer(_cfg(tmp_path, enrich_all=True),
                          Scripted(_resp([1]))).enrich([skipper])
    assert r.status is EnrichmentStatus.OK


def test_ok_backfills_template_hint_fields(tmp_path):
    t = _tmpl(1)
    EnrichmentLayer(_cfg(tmp_path), Scripted(_resp([1]))).enrich([t])
    assert t.enriched_severity == "ERROR"
    assert t.enriched_category == "drc_violation"
    assert t.enriched_description


# --- §12 performance (soft, CI-safe) --------------------------------

def test_cached_run_is_fast(tmp_path):
    ts = [_tmpl(10_000_000 + i, text=f"Net <NET> kind {i}")
          for i in range(300)]
    cfg = _cfg(tmp_path)

    def fake(s, u):
        ids = [json.loads(ln.strip().rstrip(","))["id"]
               for ln in u.splitlines() if ln.strip().startswith('{"id"')]
        return _resp(ids)

    EnrichmentLayer(cfg, Scripted(*([fake] * 100))).enrich(ts)
    t0 = time.perf_counter()
    recs = EnrichmentLayer(cfg, Scripted()).enrich(
        [_tmpl(10_000_000 + i, text=f"Net <NET> kind {i}")
         for i in range(300)])
    dt = time.perf_counter() - t0
    assert all(r.status is EnrichmentStatus.CACHED for r in recs)
    print(f"\nenrichment cached-run for 300 templates: {dt:.3f}s")
    assert dt < 5.0                                 # §12 cached target
