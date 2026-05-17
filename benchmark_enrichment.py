"""Enrichment benchmark — §12 of enrichment_design.md.

Targets: first run for ~300 enrich-worthy templates in 30-60s with
batching; a cached re-run in < 5s (cache lookups only).

By default a deterministic in-process fake model stands in for the LLM, so
this runs in CI and isolates the layer's own overhead (triage + batching +
validation + SQLite cache) from model latency. ``--ollama`` drives a real
local model to measure the genuine first-run cost.

    python benchmark_enrichment.py [--templates 300] [--ollama]
"""

from __future__ import annotations

import argparse
import json
import tempfile
import time

from logbuster.clustering.template import Template
from logbuster.enrichment import (CallableLLMClient, EnrichmentConfig,
                                   EnrichmentLayer)

_CATS = ["drc_violation", "timing_violation", "library_issue",
         "connectivity_issue", "resource_error", "config_issue"]


def _templates(n: int) -> list[Template]:
    ts = []
    for i in range(n):
        t = Template(template_id=10_000_000 + i, tool="innovus",
                     template_str=f"Net <NET> issue kind {i} on <LIBCELL>")
        t.event_count = 50 + i
        t.severity_distribution = {"ERROR": t.event_count}
        ts.append(t)
    return ts


def _fake_model(system: str, user: str) -> str:
    """Echo a well-formed classification for every id in the prompt."""
    objs = []
    for line in user.splitlines():
        line = line.strip()
        if line.startswith('{"id"'):
            tid = json.loads(line.rstrip(","))["id"]
            objs.append({"id": tid, "severity": "ERROR",
                         "category": _CATS[tid % len(_CATS)],
                         "description": "Synthetic benchmark classification.",
                         "root_cause_indicator": tid % 7 == 0})
    return json.dumps(objs)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--templates", type=int, default=300)
    ap.add_argument("--ollama", action="store_true",
                    help="use a real local Ollama model instead of the fake")
    args = ap.parse_args()

    ts = _templates(args.templates)
    client = None if args.ollama else CallableLLMClient(_fake_model)

    with tempfile.TemporaryDirectory() as d:
        cfg = EnrichmentConfig(cache_path=d)

        t0 = time.perf_counter()
        recs1 = EnrichmentLayer(cfg, client).enrich(ts)
        first = time.perf_counter() - t0

        for t in ts:                               # reset hint backfill
            t.enriched_severity = None
        t0 = time.perf_counter()
        recs2 = EnrichmentLayer(cfg, client).enrich(ts)
        cached = time.perf_counter() - t0

    ok = sum(1 for r in recs1 if r.status.value == "ok")
    hits = sum(1 for r in recs2 if r.status.value == "cached")
    backend = "ollama" if args.ollama else "fake"
    print(f"backend={backend} templates={len(ts)} "
          f"first_run={first:.2f}s (ok={ok}) "
          f"cached_run={cached:.2f}s (hits={hits}) "
          f"first_target=30-60s cached_target=<5s "
          f"{'PASS' if cached < 5 else 'FAIL'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
