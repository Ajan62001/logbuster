# Pre-code verification spikes — orchestration_design.md §9

Orchestration owns the gate between "design done" and "trust the design's
numbers". Three spikes, each with a pass bar. **Spikes 1 & 2 are hard gates**
— the design is explicitly provisional on them; **spike 3 is a non-gating
perf check**.

| # | Spike | Pass bar | Gating? | Blocks |
|---|-------|----------|---------|--------|
| 1 | Drain3 cluster-ID stability | IDs stable across `add` calls **and** reload, or fall back to template-string-hash IDs | **hard** | Clustering impl |
| 2 | Small-model JSON validity | ≥ 80 % valid JSON with `json_mode` per model, or that model is dropped | **hard** | Enrichment/Analysis impl |
| 3 | Throughput sanity | ≥ 100k events/sec parse+cluster combined | no | perf acceptance only |

```bash
python3 spikes/spike_drain3_stability.py            # gate 1
python3 spikes/spike_small_model_json.py            # gate 2 (needs Ollama)
python3 spikes/spike_throughput.py --events 300000  # spike 3 (informational)
python3 spikes/run_gates.py                         # CI: runs 1 & 2, exit≠0 on fail
```

Spike 2 needs a local Ollama. With none reachable it reports `SKIPPED`
(exit 0) so CI can run it as an allowed-skip job until a model host exists —
it never silently "passes". The design stays honestly provisional on it.

CI ordering (design §10): lint → per-layer unit → cross-layer contract →
**spikes 1 & 2 (gating)** → integration. Spike 3 is a separate non-gating
perf job.
