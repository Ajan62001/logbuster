# logbuster — parser → clustering → enrichment → analysis → storage → retrieval → orchestration

Implements the parser ([`parser_design.md`](parser_design.md)), clustering
([`clustering_design.md`](clustering_design.md)), enrichment
([`enrichment_design.md`](enrichment_design.md)), analysis/RCA
([`analysis_design.md`](analysis_design.md)), storage
([`storage_design.md`](storage_design.md)), retrieval
([`retrieval_design.md`](retrieval_design.md)) and the **orchestration**
composition root ([`orchestration_design.md`](orchestration_design.md)) — the
closing layer that loads one unified config, wires every layer against the
real Storage DAOs and drives the §4 pipeline — all v0.1.
The parser is pure stdlib; clustering uses [Drain3] when available and a
built-in pure-stdlib fallback miner when it is not; enrichment and analysis
talk to a local [Ollama] model over stdlib `urllib` and degrade gracefully
when no model is reachable.

[Drain3]: https://github.com/logpai/Drain3
[Ollama]: https://ollama.com

## Layout

| Path | § | Purpose |
|---|---|---|
| `logbuster/schema.py`            | P2  | `Event`, `Severity`, `SCHEMA_VERSION` |
| `logbuster/base.py`              | P3  | `Parser` ABC |
| `logbuster/parsers/innovus.py`   | P5  | `InnovusParser` (incl. §13.3 wrapper-prefix) |
| `logbuster/parsers/generic.py`   | P6  | `GenericParser` fallback |
| `logbuster/registry.py`          | P7  | `PARSER_REGISTRY`, `select_parser` |
| `logbuster/driver.py`            | P4,8,9 | streaming file driver + multi-tool sectioning |
| `logbuster/clustering/config.py` | C5,6,11 | `ClusteringConfig`, mask rules |
| `logbuster/clustering/masking.py`| C5  | gated ordered token masking |
| `logbuster/clustering/template.py`| C4 | `Template` + `TemplateCatalog` |
| `logbuster/clustering/miner.py`  | C1,9 | Drain3 backend + stdlib fallback |
| `logbuster/clustering/persistence.py`| C7 | save / 4 invalidation paths |
| `logbuster/clustering/layer.py`  | C3,8 | `ClusteringLayer` (process/finalize) |
| `logbuster/enrichment/schema.py` | E3  | `Enrichment`, `SemanticCategory`, `EnrichmentStatus` |
| `logbuster/enrichment/config.py` | E9  | `EnrichmentConfig` |
| `logbuster/enrichment/triage.py` | E4  | which templates earn an LLM call |
| `logbuster/enrichment/prompt.py` | E6  | versioned prompt (`PROMPT_VERSION`) |
| `logbuster/enrichment/validation.py`| E7 | structural output validation |
| `logbuster/enrichment/cache.py`  | E8  | per-model SQLite content-hash cache |
| `logbuster/enrichment/llm.py`    | E6,10 | injectable LLM client + Ollama |
| `logbuster/enrichment/layer.py`  | E5,10,11 | `EnrichmentLayer` (triage→batch→degrade) |
| `logbuster/analysis/schema.py`   | A3,8 | `Target`, `Finding`, `Confidence` + `validate_finding` |
| `logbuster/analysis/config.py`   | A11 | `AnalysisConfig` |
| `logbuster/analysis/memory.py`   | A3,14 | episodic/KB DAO ABCs + in-memory refs |
| `logbuster/analysis/context.py`  | A4  | §4.2 context construction + budget/shrink |
| `logbuster/analysis/prompt.py`   | A5  | versioned investigation prompt |
| `logbuster/analysis/confidence.py`| A6 | computed confidence + §9.2 ceiling |
| `logbuster/analysis/validation.py`| A8 | schema / cross-ref / quality gates |
| `logbuster/analysis/followups.py`| A9  | §9.1 spawn rules, depth-2 bound |
| `logbuster/analysis/report.py`   | A10 | deterministic Markdown renderer |
| `logbuster/analysis/layer.py`    | A1,7,8,12 | `AnalysisLayer` (context→call→validate→followup) |
| `logbuster/orchestration/toml_min.py` | O3 | stdlib TOML subset loader (the one every config.py deferred) |
| `logbuster/orchestration/config.py`   | O3 | unified `Config`, §3.1 precedence, §3.3 collision single-sourcing |
| `logbuster/orchestration/llm.py`      | O5 | `OrchestratedLLMClient` (per-layer model + transport retry), `ping_model` |
| `logbuster/orchestration/oplog.py`    | O6 | operational log, `redact_prompts` default-on (≠ audit log) |
| `logbuster/orchestration/pipeline.py` | O4,5.2,7.5 | preflight→parse→cluster→enrich→vector→analyze→render, resume, G2, continue |
| `logbuster/orchestration/sessions.py` | O7.4 | session cap (not GC'd) / `clean --sessions` |
| `logbuster/orchestration/cli.py`      | O7.3,12 | `run`/`continue`/`clean`; `--json` carries schema_version |
| `spikes/`                        | O9 | drain3-id-stability + small-model-JSON (hard gates) + throughput |
| `tests/`                         | P11,C12,E14,A16,O14 | unit / snapshot / property / real-corpus |
| `benchmark.py`, `benchmark_clustering.py`, `benchmark_enrichment.py` | P10,C10,E12 | throughput |

## Use

```bash
python -m logbuster <logfile>                       # parse + summary
python -m logbuster <logfile> --cluster --top 10    # + clustering
python -m logbuster <logfile> --enrich --top 10     # + enrichment (LLM)
python -m logbuster <logfile> --analyze             # + RCA report (LLM)
python -m logbuster <logfile> --analyze --analyze-debug   # + full debug trace

# Orchestrated (the composition root: real Storage DAOs, §4 pipeline)
python -m logbuster run <logfile>                   # preflight→…→render
python -m logbuster run <logfile> --json            # machine output (carries schema_version)
python -m logbuster run <logfile> --no-vector --stop-after cluster
python -m logbuster run <logfile> --set budget.max_findings=20 --force
python -m logbuster continue <logfile>              # resume budget-exhausted analyze (§7.1)
python -m logbuster clean --sessions                # §7.4

python3 spikes/run_gates.py                         # §9 hard gates (1 & 2)
python -m pytest -q                                 # full suite
python benchmark.py --lines 1000000 --tool innovus
python benchmark_clustering.py --events 1000000 [--fallback]
python benchmark_enrichment.py --templates 300 [--ollama]
```

```python
from logbuster import parse_file, ClusteringLayer, EnrichmentLayer
layer = ClusteringLayer()
for ev in layer.process(parse_file("run.log")):
    print(ev.line_no, ev.severity, ev.template_id, ev.template_str)
templates = layer.finalize()          # the Template catalog (the product)

enrichments = EnrichmentLayer().enrich(templates)   # one record / template
for e in enrichments:
    print(e.template_id, e.status, e.semantic_category, e.description)
```

```python
from logbuster.analysis import (AnalysisLayer, InMemoryEpisodicMemory,
                                 InMemoryKnowledgeBase, Target, FindingKind)
mem = InMemoryEpisodicMemory(events, templates, enrichments)  # the DAO seam
layer = AnalysisLayer(mem, InMemoryKnowledgeBase([]))         # KB optional
results = layer.analyze_all([Target(kind=FindingKind.FATAL_EVENT,
                                    primary_template_id=42)])
print(layer.report(results))                                  # §10 report.md
```

The LLM client is injectable across both LLM layers: pass any `LLMClient`
(e.g. `CallableLLMClient`) to `EnrichmentLayer(cfg, client)` /
`AnalysisLayer(mem, kb, cfg, client)` for deterministic tests and benchmarks
without a running model. The analysis layer's episodic/semantic memory is
likewise an injectable DAO ABC (`EpisodicMemory`/`KnowledgeBase`) with
in-memory reference impls, so it runs with no database — the Storage layer
is a drop-in replacement, not a dependency.

## Status vs acceptance criteria

**Parser (§14):** all met — `Event`/`Severity` frozen at `v0.1`; Innovus +
generic parsers; detection; ≈245k lines/s Innovus (≈200k wrapper-prefixed),
≈190k generic, ~13 MB RSS on 3M lines; multi-tool switching; refined against
the real logs in `innovus_log/`.

**Clustering (§12):** all met — `Template`/catalog with §4 invariants; one
lazily-created Drain3 tree per tool; ordered §5 masks; incremental stats;
persistence with all four §7.4 invalidations; every §9 edge case tested;
stdlib fallback miner so the layer never hard-depends on Drain3.

**Enrichment (§14):** `Enrichment`/`SemanticCategory`/`EnrichmentStatus`
frozen at v0.1 with the §3 invariant tripwire; §4 triage incl. `--enrich-all`
/`--enrich-none`; §5 tool-grouped priority batching with §5.3 partial- and
§5.4 whole-batch (stricter→split→isolate→FAILED) degradation; versioned §6
prompt; structural §7 validation; per-model SQLite content-hash cache (§8)
with corrupt-file degradation; all 9 §10 failure modes tested; LLM service
down → every template SKIPPED, pipeline never crashes. The reference backend
is local Ollama over stdlib `urllib` (no new dependency); the client is
injectable so the suite runs with no model present.

**Analysis (§16):** `Target`/`Finding`/`Confidence` frozen at v0.1 with the
§8.1 `validate_finding` tripwire; deterministic §4.2 context construction
that stays within the §4.1 token budget (surrounding→related→stage shrink
order, never KB/primary); versioned §5 prompt; computed §6 confidence that
cannot reach HIGH without KB/evidence backing; bounded one-round §7
follow-up retrieval (config kill-switch); full §8 validation (schema retry,
phantom kb/line stripping, quality gates) and the §8.4 failure table;
§9 follow-up rules with the §9.2 ceiling and §9.3 depth-2 bound;
byte-deterministic §10 report renderer; all 9 §12 failure modes tested
(49 analysis tests, 217 total). LLM transport is reused from enrichment;
episodic/KB access is a DAO ABC so the layer runs with no model and no
storage. `Finding`/`Target` are owned here as a provisional v0.1 contract
pending the Agent & Memory doc — the same stance enrichment takes for
`Enrichment` — every field pinned by §5.1/§6/§9/§10.

**Orchestration (§14):** all met — one unified `Config` with the §3.1
precedence (`./logagent.toml` → `~/.logagent/config.toml` → defaults, `--set`
over all) via a stdlib TOML-subset loader (the one every prior `config.py`
deferred; `tomllib` used when present); §3.3 collisions single-sourced
(`high_volume_threshold` lives in `[clustering]` and enrichment reads it; a
model→working-memory-budget table is the single source for Analysis/Retrieval)
and the §3 "one tree" consolidation (a single `[storage].root` moves every
procedural path). Preflight (phase 0) verifies config/disk/model-ping/schema/
sha256 before any parse. The strictly sequential
`parse→cluster→enrich→vector→analyze→render` pipeline drives the real
`EpisodicDAO`/`SemanticDAO`/`ProceduralDAO`, resumes from
`last_phase_completed` (kill-mid-enrich → rerun resumes at enrich), checks the
G2 finding cache per target *before* the prompt (`--force` bypasses, a hit is
audited), persists a budget-exhausted/halted analyze queue to `pending_targets`
and `continue` drains it, and re-hashes the logfile at render (§7.5 mid-run
change warning). `OrchestratedLLMClient` is a drop-in for the frozen
`enrichment.llm.LLMClient` seam that resolves the per-layer model and owns
transport retry/backoff (the layer keeps its semantic retry). Operational
logging is separate from the audit log with `redact_prompts` default-on
(confidential-domain DECISION). `--json` carries `schema_version` tied to the
DB schema (§7.3); sessions are capped, never age-expired (§7.4). Storage was
bumped to `SCHEMA_VERSION = 2` via the first real forward-only migration
(`pending_targets`) — exactly the scaffold `migrations.py` was built for.
The §9 spikes ship under `spikes/` (drain3-id-stability is a green hard gate;
small-model-JSON is the other hard gate, allowed-skip with no Ollama;
throughput is the non-gating perf check that confirms the C§10 Drain3
bottleneck). 306 tests pass (19 new, all mapping to a §14 checkbox); the
no-raw-SQL-outside-storage grep test stays green (orchestration reaches the
DB only through the DAO).

**Throughput note (C§10):** the stdlib fallback miner reaches ≈100K ev/s.
The Drain3 backend runs ≈60–65K ev/s on real Innovus logs — within the
design's stated "Drain3 50K–200K lines/sec … Drain3 is the bottleneck …
revisit with C++ Drain if insufficient". The critical fix here was removing
Drain3's per-cluster-change full-tree serialization (an O(N²) trap, ~6K→60K
ev/s); persistence is now owned by the layer (finalize/interval, C§7.3).
