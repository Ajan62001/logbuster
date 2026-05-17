"""Orchestration layer — orchestration_design.md §14 acceptance criteria.

Every test maps to a §14 checkbox (cited inline). The whole suite runs with
no model and a deterministic embedder (injected, the codebase's "fake the
engine" stance) and a hermetic ``[storage].root`` so it never touches a real
``~/.logagent`` — the §2-principle-3 DI is exactly what makes this possible.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import shutil

import pytest

from logbuster.analysis import FindingKind, Target
from logbuster.enrichment.llm import (CallableLLMClient, LLMTimeout,
                                      LLMUnreachable)
from logbuster.orchestration import (Config, ConfigError, OpLog,
                                     OrchestratedLLMClient, Pipeline,
                                     load_config, target_prompt_hash)
from logbuster.orchestration.config import (LAYER_ANALYSIS, LAYER_ENRICHMENT,
                                            LLMSettings)
from logbuster.orchestration.oplog import PROMPT_FLAG, RedactingFormatter
from logbuster.orchestration.sessions import (cap_sessions, clear_sessions,
                                              save_session)
from logbuster.storage import SCHEMA_VERSION

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "innovus")


# --- helpers --------------------------------------------------------------

def _log(tmp_path, name="basic.log"):
    dst = tmp_path / name
    shutil.copy(os.path.join(FIX, name), dst)
    return str(dst)


def _cfg(tmp_path, extra=None):
    """Hermetic config: storage tree under tmp, no real config files."""
    ov = {"storage": {"root": str(tmp_path / "state")}}
    for k, v in (extra or {}).items():
        ov.setdefault(k, {}).update(v)
    return load_config(ov, cwd_dir=str(tmp_path),
                       user_path=str(tmp_path / "nope.toml"))


def _enrich_fn(system, user):
    import re
    ids = sorted(set(int(x) for x in re.findall(r"(\d+)", user))) or [1]
    return json.dumps([{"id": i, "severity": "ERROR",
                        "category": "drc_violation",
                        "description": "deterministic fake description.",
                        "root_cause_indicator": False} for i in ids])


def _analysis_fn(_counter=itertools.count(1)):
    def fn(system, user):
        n = next(_counter)
        return json.dumps({
            "title": f"Finding {n}", "summary": f"Summary {n} of the issue.",
            "hypothesis": f"Distinct hypothesis {n} for this target here.",
            "suggested_actions": ["inspect it"], "kb_references": [],
            "self_confidence": "low", "alternatives": [],
            "evidence_event_lines": []})
    return fn


def _run(tmp_path, log, cfg, **kw):
    kw.setdefault("allow_no_llm", True)
    kw.setdefault("enrich_client", CallableLLMClient(_enrich_fn))
    kw.setdefault("analysis_client", CallableLLMClient(_analysis_fn()))
    return Pipeline(log, cfg, OpLog(cfg.logging), **kw).run()


# --- §14: unified config + precedence + invalid fails (criterion 1) -------

def test_config_precedence_user_cwd_cli(tmp_path):
    (tmp_path / "user.toml").write_text(
        '[llm]\ndefault_model = "from-user"\nmax_retries = 9\n')
    (tmp_path / "logagent.toml").write_text(
        '[llm]\ndefault_model = "from-cwd"\n')          # overrides user
    cfg = load_config({"llm": {"default_model": "from-cli"}},
                      cwd_dir=str(tmp_path),
                      user_path=str(tmp_path / "user.toml"))
    assert cfg.llm.default_model == "from-cli"           # CLI wins all
    assert cfg.llm.max_retries == 9                      # user kept (no clash)


def test_invalid_config_fails_with_specific_message(tmp_path):
    with pytest.raises(ConfigError, match=r"unknown key 'nope'"):
        load_config({"llm": {"nope": 1}}, cwd_dir=str(tmp_path),
                    user_path=str(tmp_path / "x.toml"))
    with pytest.raises(ConfigError, match=r"unknown config table"):
        load_config({"bogus": {"a": 1}}, cwd_dir=str(tmp_path),
                    user_path=str(tmp_path / "x.toml"))
    with pytest.raises(ConfigError, match=r"expected an integer"):
        load_config({"llm": {"max_retries": "lots"}}, cwd_dir=str(tmp_path),
                    user_path=str(tmp_path / "x.toml"))


def test_toml_subset_loader(tmp_path):
    p = tmp_path / "logagent.toml"
    p.write_text('# c\n[budget]\nseed_targets_max = 7  # inline cmt\n'
                 '[llm.per_layer]\nanalysis = "m-a"\n')
    cfg = load_config(cwd_dir=str(tmp_path),
                      user_path=str(tmp_path / "u.toml"))
    assert cfg.budget.seed_targets_max == 7
    assert cfg.llm.per_layer == {"analysis": "m-a"}


# --- §14: §3.3 collisions single-sourced (criterion 2) --------------------

def test_collision_high_volume_threshold_single_sourced(tmp_path):
    cfg = _cfg(tmp_path, {"clustering": {"high_volume_threshold": 4242}})
    # [enrichment] *reads* [clustering]'s value — not an independent knob.
    assert cfg.enrichment.triage.high_volume_threshold == 4242


def test_collision_working_memory_budget_single_sourced(tmp_path):
    cfg = _cfg(tmp_path, {"llm": {"per_layer": {"analysis": "llama3.2:3b"}}})
    # One model→budget table (§3.3); analysis references it for its model.
    assert cfg.analysis.working_memory_budget_tokens == \
        cfg.llm.working_memory_budget_by_model["llama3.2:3b"]


# --- §14: per-layer model resolution (criterion 5a / §7.2) ---------------

def test_per_layer_model_resolution(tmp_path):
    cfg = _cfg(tmp_path, {"llm": {"per_layer": {"enrichment": "tiny:1b"}}})
    assert cfg.llm.model_for(LAYER_ENRICHMENT) == "tiny:1b"
    assert cfg.llm.model_for(LAYER_ANALYSIS) == cfg.llm.default_model
    assert cfg.enrichment.llm.model_name == "tiny:1b"   # pushed down (cache)
    c = OrchestratedLLMClient(cfg.llm, LAYER_ENRICHMENT, cfg.enrichment.llm)
    assert c.model == "tiny:1b"
    from logbuster.enrichment.llm import LLMClient as Seam
    assert isinstance(c, Seam)                          # drop-in for the seam


# --- §14: transport retry in the client (criterion 5b) -------------------

class _FlakyTransport:
    """Raises a transport error ``fail`` times, then succeeds — the §5.1
    'transport failure is the client's' contract under test."""

    def __init__(self, fail, exc=LLMTimeout):
        self.fail = fail
        self.exc = exc
        self.calls = 0

    def complete(self, system, user):
        self.calls += 1
        if self.calls <= self.fail:
            raise self.exc("transient")
        return "ok-body"


def test_client_retries_transport_then_succeeds(tmp_path):
    cfg = _cfg(tmp_path, {"llm": {"max_retries": 2, "retry_backoff_s": 0}})
    c = OrchestratedLLMClient(cfg.llm, LAYER_ANALYSIS, cfg.analysis.llm)
    c._transport = _FlakyTransport(fail=2)
    assert c.complete("s", "u") == "ok-body"
    assert c._transport.calls == 3                       # 1 + 2 retries
    assert c.last_result.ok and c.last_result.attempts == 3


def test_client_reraises_after_exhausting_retries(tmp_path):
    cfg = _cfg(tmp_path, {"llm": {"max_retries": 1, "retry_backoff_s": 0}})
    c = OrchestratedLLMClient(cfg.llm, LAYER_ANALYSIS, cfg.analysis.llm)
    c._transport = _FlakyTransport(fail=9, exc=LLMUnreachable)
    with pytest.raises(LLMUnreachable):                  # layer's job resumes
        c.complete("s", "u")
    assert c._transport.calls == 2                       # 1 + 1 retry
    # The never-raising §5.3 path returns ok=False instead of raising.
    r = c.result("s", "u")
    assert r.ok is False and "LLMUnreachable" in r.error


# --- §14: operational logging separate; redact default-on (criterion 7) --

def test_redacting_formatter_default_on(tmp_path):
    fmt = RedactingFormatter(redact=True)
    rec = logging.makeLogRecord(
        {"msg": "SECRET DESIGN DATA", "levelno": logging.DEBUG,
         PROMPT_FLAG: True})
    assert "SECRET DESIGN DATA" not in fmt.format(rec)
    assert "redacted" in fmt.format(rec)
    plain = logging.makeLogRecord({"msg": "phase parse", "levelno": 20})
    assert "phase parse" in fmt.format(plain)            # non-prompt kept


def test_redact_default_is_on_and_optout_works(tmp_path):
    assert _cfg(tmp_path).logging.redact_prompts is True
    off = RedactingFormatter(redact=False)
    rec = logging.makeLogRecord(
        {"msg": "VISIBLE", "levelno": logging.DEBUG, PROMPT_FLAG: True})
    assert "VISIBLE" in off.format(rec)


# --- §14: pipeline order + resume + kill-mid-enrich (criterion 4) --------

def test_pipeline_phase_order_and_json_schema_version(tmp_path):
    log = _log(tmp_path)
    r = _run(tmp_path, log, _cfg(tmp_path))
    assert [p.name for p in r.phases] == [
        "parse", "cluster", "enrich", "vector", "analyze", "render"]
    assert all(p.status in ("ran", "skipped") for p in r.phases)
    assert os.path.exists(log + ".db") and os.path.exists(log + ".report.md")
    # §7.3: --json carries schema_version, tied to the DB schema.
    assert r.to_json_dict()["schema_version"] == SCHEMA_VERSION == 2


def test_resume_skips_completed_phases(tmp_path):
    log = _log(tmp_path)
    _run(tmp_path, log, _cfg(tmp_path))
    r2 = _run(tmp_path, log, _cfg(tmp_path))             # everything committed
    by = {p.name: p.status for p in r2.phases}
    assert by["parse"] == by["cluster"] == by["enrich"] == "resumed"
    assert by["render"] == "ran"                         # idempotent post-step


def test_kill_mid_enrich_resumes_at_enrich(tmp_path):
    log = _log(tmp_path)
    r1 = _run(tmp_path, log, _cfg(tmp_path), stop_after="cluster")
    assert [p.name for p in r1.phases][-1] == "cluster"  # stopped before enrich
    r2 = _run(tmp_path, log, _cfg(tmp_path))
    by = {p.name: p.status for p in r2.phases}
    assert by["parse"] == "resumed" and by["cluster"] == "resumed"
    assert by["enrich"] == "ran"                          # resumed *at* enrich


# --- §14: G2 finding cache pre-prompt; --force bypasses; hit audited ------

def test_g2_finding_cache_hit_and_force_bypass(tmp_path):
    log = _log(tmp_path)
    seeds = [Target(kind=FindingKind.GENERIC_ISSUE,
                    primary_template_id=10_000_001 + i) for i in range(3)]
    _run(tmp_path, log, _cfg(tmp_path), seed_targets=seeds)
    os.remove(log + ".db")                                # clean re-analyze
    r2 = _run(tmp_path, log, _cfg(tmp_path), seed_targets=seeds)
    assert r2.finding_cache_hits > 0
    assert any("finding_cache_hit" in a for a in r2.audit_tail)
    os.remove(log + ".db")
    r3 = _run(tmp_path, log, _cfg(tmp_path), seed_targets=seeds, force=True)
    assert r3.finding_cache_hits == 0                     # §5.2 --force bypass


def test_target_prompt_hash_is_stable_and_pinned():
    t = Target(kind=FindingKind.FATAL_EVENT, primary_template_id=7)
    a = target_prompt_hash(t, "v1", "m")
    assert a == target_prompt_hash(t, "v1", "m")          # deterministic
    assert a != target_prompt_hash(t, "v2", "m")          # version pin
    assert a != target_prompt_hash(t, "v1", "m2")         # model pin


# --- §14: continue + pending_targets (criterion 8a / §7.1) ---------------

def test_budget_exhaustion_persists_then_continue_drains(tmp_path):
    log = _log(tmp_path)
    seeds = [Target(kind=FindingKind.GENERIC_ISSUE,
                    primary_template_id=10_000_001 + i) for i in range(4)]
    r1 = _run(tmp_path, log, _cfg(tmp_path, {"budget": {"max_findings": 2}}),
              seed_targets=seeds)
    assert r1.findings == 2 and r1.pending_targets == 2
    assert [p.status for p in r1.phases if p.name == "analyze"][0] == \
        "stopped"                                         # not committed
    r2 = _run(tmp_path, log, _cfg(tmp_path), continue_run=True)
    assert r2.pending_targets == 0 and r2.findings == 2
    assert [p.status for p in r2.phases if p.name == "analyze"][0] == "ran"


# --- §14: mid-run logfile-change warning (criterion 8b / §7.5) -----------

def test_midrun_logfile_change_warns(tmp_path):
    log = _log(tmp_path)
    pipe = Pipeline(log, _cfg(tmp_path), OpLog(_cfg(tmp_path).logging),
                    allow_no_llm=True,
                    enrich_client=CallableLLMClient(_enrich_fn),
                    analysis_client=CallableLLMClient(_analysis_fn()))
    pipe.preflight()
    with open(log, "a") as fh:
        fh.write("\nINFO appended between preflight and render\n")
    r = pipe.run()
    assert r.logfile_changed_midrun is True
    body = open(log + ".report.md", encoding="utf-8").read()
    assert "modified during analysis" in body             # §7.5 report note


# --- §14: session cap, not GC'd; clean clears all (criterion 8c / §7.4) --

def test_session_cap_keeps_newest_not_age_expired(tmp_path):
    cfg = _cfg(tmp_path, {"knowledge_base": {"max_sessions": 3}})
    paths = [save_session(cfg, f"s{i}", {"n": i}) for i in range(5)]
    kept = os.listdir(cfg.storage.sessions_dir)
    assert len(kept) == 3                                 # capped
    assert os.path.basename(paths[-1]) in kept            # newest survives
    assert clear_sessions(cfg) == 3                        # clean --sessions
    assert cap_sessions(cfg) == 0                          # empty is fine


# --- §14: preflight fails before work on a bad logfile (criterion 3) -----

def test_preflight_missing_logfile_fails_before_parse(tmp_path):
    from logbuster.orchestration import PreflightError
    cfg = _cfg(tmp_path)
    p = Pipeline(str(tmp_path / "nope.log"), cfg, OpLog(cfg.logging),
                 allow_no_llm=True)
    with pytest.raises(PreflightError, match="logfile not found"):
        p.run()
