"""CI gate harness — orchestration_design.md §9 / §10.

Runs the two **hard** gates (spike 1, spike 2) and exits non-zero if either
fails. Spike 2's allowed-skip (no Ollama) is *not* a failure — it stays
honestly provisional, not silently green. Spike 3 is non-gating and is run
by a separate perf job, not here (§10 CI ordering).
"""

from __future__ import annotations

import os
import subprocess
import sys

HERE = os.path.dirname(__file__)
GATES = ("spike_drain3_stability.py", "spike_small_model_json.py")


def main() -> int:
    rc = 0
    for g in GATES:
        print(f"\n=== {g} ===")
        r = subprocess.run([sys.executable, os.path.join(HERE, g)])
        if r.returncode != 0:
            print(f"GATE FAILED: {g}")
            rc = 1
    print("\nALL GATES PASSED" if rc == 0 else "\nGATE FAILURE — design "
          "is provisional on §9; act before relying on its numbers.")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
