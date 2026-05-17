"""Throughput benchmark — §10.

Generates a synthetic log of a given size, parses it, reports lines/sec.
Targets: Innovus >= 200k lines/sec, generic >= 100k lines/sec.

    python benchmark.py --lines 2000000 --tool innovus
"""

from __future__ import annotations

import argparse
import os
import tempfile
import time

from logbuster.parsers import GenericParser, InnovusParser

_INNOVUS_CYCLE = [
    "innovus {n}> place_design -effort high",
    "**INFO: (IMPSP-1100): step {n} progressing",
    "**WARN: (ENCSP-1100): net n{n} has no driver",
    "    continuing without a driver",
    "ordinary status line number {n}",
]
_GENERIC_CYCLE = [
    "2024-03-11 09:15:02 INFO step {n} progressing",
    "2024-03-11 09:15:03 WARNING resource pressure on {n}",
    "ERROR (DB-204): transient failure {n}",
    "plain unremarkable line {n}",
]


def _write_log(path: str, n_lines: int, tool: str) -> None:
    cycle = _INNOVUS_CYCLE if tool == "innovus" else _GENERIC_CYCLE
    with open(path, "w") as f:
        if tool == "innovus":
            f.write("#  Cadence Innovus(R) Implementation System.\n")
            f.write("#  Version: v21.13-s100_1\n")
        i = 0
        while i < n_lines:
            f.write(cycle[i % len(cycle)].format(n=i) + "\n")
            i += 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lines", type=int, default=1_000_000)
    ap.add_argument("--tool", choices=["innovus", "generic"],
                    default="innovus")
    args = ap.parse_args()

    target = 200_000 if args.tool == "innovus" else 100_000
    parser = InnovusParser() if args.tool == "innovus" else GenericParser()

    fd, path = tempfile.mkstemp(suffix=".log")
    os.close(fd)
    try:
        _write_log(path, args.lines, args.tool)
        with open(path, "r", errors="replace") as f:
            gen = ((i, ln.rstrip("\n")) for i, ln in enumerate(f, 1))
            t0 = time.perf_counter()
            count = sum(1 for _ in parser.parse(gen))
            dt = time.perf_counter() - t0
    finally:
        os.unlink(path)

    lps = args.lines / dt if dt else float("inf")
    print(f"tool={args.tool} lines={args.lines:,} events={count:,} "
          f"time={dt:.2f}s throughput={lps:,.0f} lines/sec "
          f"target={target:,} "
          f"{'PASS' if lps >= target else 'FAIL'}")
    return 0 if lps >= target else 1


if __name__ == "__main__":
    raise SystemExit(main())
