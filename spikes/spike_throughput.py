"""Spike 3 (non-gating) — throughput sanity. §9.3.

Parser + Clustering on a synthetic Innovus-ish log. Pass bar: ≥ 100k
events/sec combined (the floor every prior doc assumed). **Not a gate** — a
miss informs a decision (optimise, or relax the documented target), it does
not block. Always exits 0; the number is the deliverable.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from logbuster.clustering import ClusteringLayer                    # noqa: E402
from logbuster.driver import FileParser                             # noqa: E402

FLOOR = 100_000


def _synthetic(path: str, n: int) -> None:
    stages = ("init_design", "place_design", "clock_design",
              "route_design", "opt_design")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#  Cadence Innovus(R) Implementation System.\n")
        fh.write("#  Version: v21.13\n")
        for i in range(1, n + 1):
            st = stages[i % len(stages)]
            if i % 997 == 0:
                fh.write(f"**ERROR: (ENCSP-{i % 50}): net n_{i} unplaced "
                         f"in region ({i}, {i + 3}) during {st}\n")
            elif i % 50 == 0:
                fh.write(f"**WARN: slack -0.0{i % 9}ns on path p_{i} [{st}]\n")
            else:
                fh.write(f"INFO: {st}: processed cell U{i} at "
                         f"({i % 1000}, {i % 700}) ok\n")


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", type=int, default=300_000)
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory() as d:
        log = os.path.join(d, "synthetic.log")
        _synthetic(log, args.events)
        layer = ClusteringLayer()
        t0 = time.perf_counter()
        n = 0
        for _ in layer.process(FileParser(log).events()):
            n += 1
        layer.finalize()
        dt = time.perf_counter() - t0

    eps = n / dt if dt else 0.0
    print(f"events={n} time={dt:.2f}s throughput={eps:,.0f} ev/s "
          f"(floor {FLOOR:,})")
    if eps >= FLOOR:
        print("OK: meets the documented ≥100k ev/s floor.")
    else:
        print("BELOW FLOOR (non-gating): decide — optimise, or relax the "
              "documented target (§9.3). Note: pure-CPython Drain3 is the "
              "C§10-acknowledged bottleneck; the stdlib fallback clears it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
