"""Clustering layer — clustering_design.md §3-§12."""

import json
import os
import time
from datetime import datetime

import pytest

from logbuster.clustering import (
    ClusteringConfig,
    ClusteringLayer,
    Masker,
)
from logbuster.clustering.miner import _HAVE_DRAIN3
from logbuster.clustering.template import NO_STAGE
from logbuster.schema import Event, Severity


def _ev(line, body, *, tool="innovus", sev=Severity.WARN, stage="routing",
        mid=None, ts=None):
    return Event(
        line_no=line, line_span=(line, line), raw_text=body, tool=tool,
        tool_version=None, parser_name="InnovusParser",
        parser_confidence=1.0, timestamp=ts, severity=sev,
        severity_raw=None, message_id=mid, stage=stage,
        command_context=None, body=body,
    )


def _cfg(tmp_path, **kw) -> ClusteringConfig:
    c = ClusteringConfig(persistence_path=str(tmp_path))
    for k, v in kw.items():
        setattr(c, k, v)
    return c


# --- §5 masking -----------------------------------------------------

def test_mask_order_specific_before_num():
    m = Masker(ClusteringConfig())
    out = m.mask(
        "net clk_div_2 at (12.5, 3.0) cell INVX1_HVT path /a/b/c.v "
        "addr 0xff val 451 lib tcb/INVX1", "innovus")
    assert "<NET>" in out and "<COORD>" in out and "<CELL>" in out
    assert "<PATH>" in out and "<HEX>" in out and "<LIBCELL>" in out
    assert "<NUM>" in out                      # the standalone 451
    assert "12.5" not in out and "451" not in out  # nothing numeric leaks


def test_generic_tool_gets_only_generic_masks():
    m = Masker(ClusteringConfig())
    # "clk_2" is an innovus <NET> token; under generic scope it must not be
    # masked as <NET> (only generic masks apply, §8).
    out = m.mask("signal clk_2 value 99", "generic")
    assert "<NET>" not in out
    assert out == "signal clk_2 value <NUM>"


def test_long_body_truncated_before_masking():
    c = ClusteringConfig()
    c.truncate_body_chars = 20
    m = Masker(c)
    assert len(m.mask("x" * 1000, "generic")) <= 20


# --- §3 streaming / lazy / stable ids --------------------------------

def test_template_ids_filled_and_stable(tmp_path):
    layer = ClusteringLayer(_cfg(tmp_path))
    evs = [
        _ev(1, "Net foo_1 has no driver"),
        _ev(2, "Net foo_2 has no driver"),
        _ev(3, "Net foo_3 has no driver"),
        _ev(4, "Totally different kind of message here"),
    ]
    out = list(layer.process(iter(evs)))
    assert all(e.template_id is not None for e in out)
    assert all(e.template_str for e in out)
    # The three "Net <NET> has no driver" lines collapse to one template.
    assert out[0].template_id == out[1].template_id == out[2].template_id
    assert out[3].template_id != out[0].template_id


def test_lazy_miner_per_tool_and_distinct_id_blocks(tmp_path):
    layer = ClusteringLayer(_cfg(tmp_path))
    assert layer.miners == {}                     # nothing created yet
    list(layer.process(iter([_ev(1, "hello world", tool="innovus")])))
    assert set(layer.miners) == {"innovus"}       # lazy: only innovus
    list(layer.process(iter([_ev(2, "hello world", tool="generic",
                                 stage=None)])))
    assert set(layer.miners) == {"innovus", "generic"}
    cat = {t.tool: t for t in layer.finalize()}
    # Identical body, different tools → different ids, different trees (§9).
    assert cat["innovus"].template_id != cat["generic"].template_id


# --- §4 catalog invariants ------------------------------------------

def test_catalog_invariants(tmp_path):
    layer = ClusteringLayer(_cfg(tmp_path))
    evs = [
        _ev(1, "Net a_1 floating", sev=Severity.ERROR, stage="routing"),
        _ev(2, "Net a_2 floating", sev=Severity.ERROR, stage="cts"),
        _ev(3, "Net a_3 floating", sev=Severity.WARN, stage=None),
    ]
    list(layer.process(iter(evs)))
    [t] = layer.finalize()
    assert t.event_count == 3
    assert sum(t.severity_distribution.values()) == t.event_count
    assert sum(t.stage_distribution.values()) == t.event_count
    assert None not in t.severity_distribution
    assert None not in t.stage_distribution
    assert t.stage_distribution[NO_STAGE] == 1     # the stage=None event
    assert t.first_line <= t.last_line
    assert t.is_error_template is True             # ERROR is the majority
    assert t.spans_multiple_stages is True         # routing + cts


def test_time_span_and_high_volume(tmp_path):
    c = _cfg(tmp_path, high_volume_threshold=2)
    layer = ClusteringLayer(c)
    evs = [_ev(i, "repeating line value v",
               ts=datetime(2024, 1, 1, 0, 0, i)) for i in range(5)]
    list(layer.process(iter(evs)))
    [t] = layer.finalize()
    assert t.is_high_volume is True                # 5 > 2
    assert t.time_span_seconds == 4.0
    assert t.first_seen == datetime(2024, 1, 1, 0, 0, 0)


# --- §9 edge cases ---------------------------------------------------

def test_empty_body_skips_clustering(tmp_path):
    layer = ClusteringLayer(_cfg(tmp_path))
    [e] = list(layer.process(iter([_ev(1, "   ")])))
    assert e.template_id is None and e.template_str is None
    assert len(layer.catalog) == 0


def test_miner_exception_does_not_crash_pipeline(tmp_path):
    layer = ClusteringLayer(_cfg(tmp_path))

    class Boom:
        backend = "drain3"

        def add(self, masked):
            raise RuntimeError("drain3 blew up")

        def save(self):
            pass

    layer.miners["innovus"] = Boom()
    out = list(layer.process(iter([_ev(1, "anything at all")])))
    assert out[0].template_id is None              # §9: continue, no crash
    assert any("cluster error" in a for a in layer.audit)


def test_identical_bodies_distinct_tools(tmp_path):
    layer = ClusteringLayer(_cfg(tmp_path))
    out = list(layer.process(iter([
        _ev(1, "same body text", tool="innovus"),
        _ev(2, "same body text", tool="generic", stage=None),
    ])))
    assert out[0].template_id != out[1].template_id


# --- §7 persistence + invalidation ----------------------------------

def _run(tmp_path, **cfgkw):
    layer = ClusteringLayer(_cfg(tmp_path, **cfgkw))
    list(layer.process(iter([_ev(1, "Net p_1 has no driver"),
                             _ev(2, "Net p_2 has no driver")])))
    tid = layer.catalog.snapshot()[0].template_id
    layer.finalize()
    return layer, tid


def test_persistence_saves_and_reloads(tmp_path):
    layer1, tid1 = _run(tmp_path)
    assert any("state=fresh" in a for a in layer1.audit)
    assert os.path.exists(tmp_path / "innovus.meta.json")

    layer2 = ClusteringLayer(_cfg(tmp_path))
    out = list(layer2.process(iter([_ev(9, "Net p_9 has no driver")])))
    assert any("state=loaded" in a for a in layer2.audit)
    # Tree preserved → stable id across runs (§7.5).
    assert out[0].template_id == tid1


def test_manual_invalidation(tmp_path):
    _run(tmp_path)
    assert ClusteringLayer.clear_cache("innovus", _cfg(tmp_path)) is True
    assert not os.path.exists(tmp_path / "innovus.json")
    layer = ClusteringLayer(_cfg(tmp_path))
    list(layer.process(iter([_ev(1, "x y z")])))
    assert any("state=fresh" in a for a in layer.audit)


def test_age_invalidation(tmp_path):
    _run(tmp_path)
    old = time.time() - 40 * 86400
    os.utime(tmp_path / "innovus.json", (old, old))
    layer = ClusteringLayer(_cfg(tmp_path, max_age_days=30))
    list(layer.process(iter([_ev(1, "Net p_1 has no driver")])))
    assert any("state=aged" in a for a in layer.audit)
    assert not os.path.exists(tmp_path / "innovus.json") or \
        os.path.getmtime(tmp_path / "innovus.json") > old + 1


def test_mask_config_change_invalidation(tmp_path):
    _run(tmp_path)
    # Drop the last mask → mask hash changes → saved tree discarded (§7.4.3).
    changed = _cfg(tmp_path)
    changed.masks = changed.masks[:-1]
    layer = ClusteringLayer(changed)
    list(layer.process(iter([_ev(1, "Net p_1 has no driver")])))
    assert any("state=config-changed" in a for a in layer.audit)


def test_corrupt_state_falls_back_to_fresh(tmp_path):
    layer1, _ = _run(tmp_path)
    # Corrupt the state but keep a matching meta so a load is attempted.
    (tmp_path / "innovus.json").write_text("}{ not valid !!!")
    layer2 = ClusteringLayer(_cfg(tmp_path))
    out = list(layer2.process(iter([_ev(1, "Net p_1 has no driver")])))
    assert out[0].template_id is not None          # no crash, kept going
    if _HAVE_DRAIN3:
        assert any("corrupt state discarded" in a for a in layer2.audit)


# --- fallback miner (§9 resilience) ----------------------------------

def test_forced_fallback_miner_clusters_and_persists(tmp_path):
    c = _cfg(tmp_path, force_fallback_miner=True)
    layer = ClusteringLayer(c)
    out = list(layer.process(iter([
        _ev(1, "Net z_1 has no driver"),
        _ev(2, "Net z_2 has no driver"),
    ])))
    assert layer.miners["innovus"].backend == "fallback"
    assert out[0].template_id == out[1].template_id     # collapsed
    layer.finalize()
    assert os.path.exists(tmp_path / "innovus.fallback.json")

    layer2 = ClusteringLayer(_cfg(tmp_path, force_fallback_miner=True))
    list(layer2.process(iter([_ev(3, "Net z_3 has no driver")])))
    assert any("state=loaded" in a for a in layer2.audit)


# --- §10 throughput (soft, CI-safe) ----------------------------------

@pytest.mark.skipif(not _HAVE_DRAIN3, reason="drain3 required")
def test_throughput_reasonable(tmp_path):
    layer = ClusteringLayer(_cfg(tmp_path))
    n = 30_000
    evs = (_ev(i, f"Net sig_{i % 500} has no driver value {i}")
           for i in range(n))
    t0 = time.perf_counter()
    cnt = sum(1 for _ in layer.process(evs))
    dt = time.perf_counter() - t0
    assert cnt == n
    rate = n / dt
    # §10 target is 100K/s; assert a generous CI-safe floor and surface it.
    print(f"\nclustering throughput ~{rate:,.0f} events/sec")
    assert rate > 20_000
