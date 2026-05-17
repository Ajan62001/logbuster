"""Spike 2 (hard gate) — small-model JSON validity. §9.2.

Run the *v1* Enrichment and Analysis prompts against the candidate models
with ``json_mode`` on, over a batch of real-ish templates, and measure the
fraction that returns parseable JSON. Pass bar: **≥ 80 %** per model, else
that model is dropped from the supported set.

Needs a local Ollama. With none reachable this prints ``SKIPPED`` and exits
0 — CI runs it as an allowed-skip until a model host exists; it never
silently "passes" (the design stays honestly provisional on §9.2).
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from logbuster.clustering.template import Template                  # noqa: E402
from logbuster.enrichment.config import EnrichmentConfig            # noqa: E402
from logbuster.enrichment.prompt import (build_system_prompt,       # noqa: E402
                                         build_user_prompt)
from logbuster.orchestration.config import (LAYER_ENRICHMENT,       # noqa: E402
                                            load_config)
from logbuster.orchestration.llm import OrchestratedLLMClient, ping_model  # noqa: E402,E501

CANDIDATES = ["qwen2.5:7b-instruct", "llama3.2:3b", "phi3:mini"]
N = 50
PASS_BAR = 0.80


def _templates(n: int) -> list[Template]:
    out = []
    for i in range(1, n + 1):
        t = Template(template_id=i, tool="innovus",
                     template_str=f"Net <NET> unplaced in region <NUM> "
                                  f"during stage step {i}")
        t.event_count = 10 + i
        t.severity_distribution = {"ERROR": t.event_count}
        out.append(t)
    return out


def main() -> int:
    cfg = load_config()
    base = cfg.llm.base_url
    templates = _templates(N)
    ecfg = EnrichmentConfig()

    any_model = False
    failures: list[str] = []
    for model in CANDIDATES:
        ok, detail = ping_model(base, model, timeout_s=5)
        if not ok:
            print(f"- {model}: unavailable ({detail})")
            continue
        any_model = True
        client = OrchestratedLLMClient(
            cfg.llm, LAYER_ENRICHMENT, ecfg.llm, json_mode=True)
        client.model = model                  # pin this candidate
        client._transport.cfg.model_name = model
        valid = 0
        for i in range(0, N, ecfg.batch_size()):
            batch = templates[i:i + ecfg.batch_size()]
            system = build_system_prompt()
            user = build_user_prompt("innovus", batch)
            try:
                raw = client.complete(system, user)
                json.loads(raw)
                valid += len(batch)
            except Exception:
                pass
        frac = valid / N
        verdict = "PASS" if frac >= PASS_BAR else "FAIL — drop from set"
        print(f"- {model}: {frac:.0%} valid JSON ({verdict})")
        if frac < PASS_BAR:
            failures.append(model)

    if not any_model:
        print("SKIPPED: no candidate model reachable on "
              f"{base} (allowed-skip; §9.2 stays provisional)")
        return 0
    if failures:
        print(f"FAIL (gate 2): below {PASS_BAR:.0%} — {failures} must be "
              f"dropped from the supported set (§9.2).")
        return 1
    print(f"PASS (gate 2): every reachable model ≥ {PASS_BAR:.0%}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
