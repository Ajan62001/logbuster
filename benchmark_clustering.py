"""Clustering throughput benchmark — §10 of clustering_design.md.

Target: >= 100K events/sec on the Innovus tool.

    python benchmark_clustering.py --events 1000000 [--fallback]
"""

from __future__ import annotations

import argparse
import tempfile
import time

from logbuster.clustering import ClusteringConfig, ClusteringLayer
from logbuster.schema import Event, Severity

# Representative Innovus-ish bodies (post-parser: severity/id already lifted).
_CYCLE = [
    "Net {n} has no driver in the current view",
    "Cell inst_{n} overlaps with blockage at ({x}.0, {y}.5)",
    "The RC network is incomplete for net sig_{n}",
    "LAYER metal{m} has been found in the database",
    "Routing track utilization is {p} percent on layer M{m}",
    "Timing path from reg_{n} to reg_{k} has slack -0.0{p}",
]


def _events(n: int):
    for i in range(n):
        body = _CYCLE[i % len(_CYCLE)].format(
            n=f"foo_{i % 4000}", x=i % 900, y=i % 700, m=i % 9,
            p=i % 100, k=i % 4000)
        yield Event(
            line_no=i + 1, line_span=(i + 1, i + 1), raw_text=body,
            tool="innovus", tool_version=None, parser_name="InnovusParser",
            parser_confidence=1.0, timestamp=None, severity=Severity.WARN,
            severity_raw=None, message_id=None,
            stage="routing", command_context=None, body=body,
        )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", type=int, default=1_000_000)
    ap.add_argument("--fallback", action="store_true",
                    help="benchmark the stdlib fallback miner")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as d:
        cfg = ClusteringConfig(persistence_path=d,
                               force_fallback_miner=args.fallback)
        layer = ClusteringLayer(cfg)
        t0 = time.perf_counter()
        cnt = sum(1 for _ in layer.process(_events(args.events)))
        templates = layer.finalize()
        dt = time.perf_counter() - t0

    rate = cnt / dt if dt else float("inf")
    target = 100_000
    print(f"backend={'fallback' if args.fallback else 'drain3'} "
          f"events={cnt:,} templates={len(templates):,} "
          f"time={dt:.2f}s throughput={rate:,.0f} events/sec "
          f"target={target:,} "
          f"{'PASS' if rate >= target else 'FAIL'}")
    return 0 if rate >= target else 1


if __name__ == "__main__":
    raise SystemExit(main())
