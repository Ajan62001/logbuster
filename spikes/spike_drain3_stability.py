"""Spike 1 (hard gate) — Drain3 cluster-ID stability. §9.1.

Feed a representative log through clustering *twice in one process* and then
through a *fresh layer that reloads the persisted tree*, and assert that a
template present in both passes keeps the same id. If it does not, the design
must switch to template-string-hash ids (Clustering §13 open question 2
fallback) — this spike is what tells us which.

Exit 0 = stable (or the fallback-hash path is in effect and *is* stable);
exit 1 = unstable → the design's id assumption does not hold, act on it.
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from logbuster.clustering import ClusteringConfig, ClusteringLayer  # noqa: E402
from logbuster.driver import FileParser                             # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), "..", "tests",
                       "fixtures", "innovus", "real_wrapped.log")


def _ids(log: str, persist_dir: str) -> dict[str, int]:
    cfg = ClusteringConfig()
    cfg.persistence_path = persist_dir
    layer = ClusteringLayer(cfg)
    for _ in layer.process(FileParser(log).events()):
        pass
    return {t.template_str: t.template_id for t in layer.finalize()}


def main() -> int:
    log = os.path.abspath(FIXTURE)
    if not os.path.isfile(log):
        print(f"SKIPPED: fixture missing ({log})")
        return 0
    with tempfile.TemporaryDirectory() as d:
        first = _ids(log, d)
        second = _ids(log, d)              # same process, re-fed
        reload = _ids(log, d)             # fresh layer, reloads persisted

        common_2 = set(first) & set(second)
        common_r = set(first) & set(reload)
        drift_2 = {k for k in common_2 if first[k] != second[k]}
        drift_r = {k for k in common_r if first[k] != reload[k]}

    print(f"templates: pass1={len(first)} pass2={len(second)} "
          f"reload={len(reload)}")
    print(f"shared(1∩2)={len(common_2)} drift={len(drift_2)} | "
          f"shared(1∩reload)={len(common_r)} drift={len(drift_r)}")
    if drift_2 or drift_r:
        print("FAIL (gate 1): cluster ids are NOT stable for unchanged "
              "templates — switch to template-string-hash ids "
              "(Clustering §13 OQ2). Examples:")
        for k in list(drift_2 | drift_r)[:3]:
            print(f"  {k[:80]!r}")
        return 1
    print("PASS (gate 1): cluster ids stable across re-feed and reload.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
