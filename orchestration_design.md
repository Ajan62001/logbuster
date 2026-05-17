# Log Agent — Orchestration Layer Design

**Status:** Draft v0.1 (final layer doc)
**Scope:** The wiring. Unified config schema, the system-level pipeline contract, dependency injection, the LLM client abstraction, operational logging, the pre-code verification spikes, and the build/test structure. **Resolves every gap the other 9 docs flagged for Orchestration** — each resolution is marked as an explicit DECISION you can override.
**Owns no novel runtime behavior.** Orchestration assembles components that already have firm contracts. Where a decision was deferred here, it is decided here, not invented.
**Goal:** Close the design. After this doc, the full system is specified and the open inbox is empty.

---

## 1. What This Layer Does

Orchestration is the composition root. It:

1. Loads and validates one unified config.
2. Constructs every layer with its dependencies (DAOs, LLM client, config) — dependency injection, no globals.
3. Drives the **sequential pipeline** (the system-level statement of Storage G1).
4. Provides the **LLM client abstraction** every LLM-touching layer assumed but none specified.
5. Owns operational logging (distinct from the agent audit log).
6. Defines the pre-code spikes and the build/test/CI structure.

It is the only place that knows about all layers at once. That is precisely why every cross-layer gap was routed here.

---

## 2. Design Principles

1. **Composition root, not a god object.** Orchestration *constructs* and *sequences*; it does not contain layer logic. A rule that belongs in a layer must not leak up here (mirror of Interaction Principle 1, one level up).
2. **One config, validated once, injected everywhere.** No layer reads files or env directly. Config is parsed and type-checked at startup; a bad config fails before the pipeline starts.
3. **Explicit dependencies.** Every layer receives what it needs via constructor injection. No global singletons, no service locator. This is what made every prior layer unit-testable in isolation; Orchestration must not undermine it.
4. **The pipeline is strictly sequential in v1.** parse → cluster → enrich → vector → analyze → render. Each phase fully completes and commits before the next. Streaming across phases is a named v2 item, not a v1 assumption (consistent with Storage §2 Principle 7).
5. **Decisions, not inventions.** Where a gap was deferred here, this doc *decides* and labels it `DECISION`. It does not quietly introduce behavior no layer asked for.
6. **Fail before work.** Config errors, missing models, unwritable output, schema-version mismatch — all detected in a pre-flight phase before the expensive parse begins.

---

## 3. The Unified Config

Every prior doc defined a `[layer]` TOML block in isolation. Here they are assembled, collision-checked, and given load semantics. This is the authoritative schema; per-doc blocks are views into it.

### 3.1 Resolution order

`logagent.toml` (cwd) → `~/.logagent/config.toml` → built-in defaults, with CLI flags overriding all. Lower precedence merged under higher. Resolved once at startup into a frozen typed `Config` object; layers get the sub-slice they need, never the raw file.

### 3.2 Assembled schema (collision-checked)

```toml
[llm]                              # NEW — the shared client config (§5)
base_url = "http://localhost:11434"
default_model = "qwen2.5:7b-instruct"
request_timeout_s = 60
max_retries = 2

[llm.per_layer]                    # DECISION (audit A1 + Interaction §9.2): RESOLVED
# Empty ⇒ every layer uses default_model. Override per layer as needed.
# enrichment = "llama3.2:3b"       # e.g. cheap model for classification
# analysis   = "qwen2.5:7b-instruct"
# chat       = "qwen2.5:7b-instruct"
# retrieval_intent = "llama3.2:3b" # the one optional intent call (Retrieval §4.2)

[pipeline]
phases = ["parse","cluster","enrich","vector","analyze","render"]  # fixed order, v1
stop_after = ""                    # debugging: halt after a named phase

[parser]      # Parser doc §… (unchanged; assumed_immutable now explicit, §8)
[clustering]  # Clustering §11 block
[enrichment]  # Enrichment §9 block
[analysis]    # Analysis §11 block
[retrieval]   # Retrieval §11 block
[storage]     # Storage: store_raw_text policy, etc.
[knowledge_base]  # KB paths, review settings
[budget]      # Agent §4.3 budgets
[logging]     # NEW — operational logging (§6)
level = "info"                     # error|warn|info|debug
file = ""                          # empty ⇒ stderr only
```

### 3.3 Collision check (done while assembling)

Cross-doc knob audit, performed as part of writing this doc:

- `high_volume_threshold` appears in **Clustering §11** *and* **Enrichment §9** (the seed-coupling noted in the clustering review). DECISION: it is **one** value, defined in `[clustering]`, and `[enrichment]` *reads it* — not a second independent knob. Removes a latent inconsistency where they could drift apart and the Agent's `seed_top_error_templates` would behave unpredictably.
- `working_memory_budget_tokens` appears in **Agent §2.1**, **Analysis §11**, **Retrieval §11**. DECISION: defined once per *model* in `[llm]` (a model→budget table), and Analysis/Retrieval reference it. A single source for "how big is this model's safe window."
- `prompt_version` is per-LLM-layer (Enrichment, Analysis distinct). Kept separate by design — they version independently. Confirmed *not* a collision.
- All other blocks are disjoint. No further collisions.

This collision pass is itself a deliverable — it's the cross-doc config audit the second-audit-pass would have produced for config specifically.

---

## 4. The Pipeline Contract (system-level statement of Storage G1)

Storage §9 gave per-DB crash-resume. No doc stated the *system-level* sequence with phase ownership. Here it is, authoritatively:

| # | Phase | Owner layer | Reads | Writes | Commit boundary |
|---|-------|-------------|-------|--------|-----------------|
| 0 | preflight | Orchestration | config, model availability, disk | — | (no DB yet) |
| 1 | parse | Parser | logfile | `events`, `meta` | after full file |
| 2 | cluster | Clustering | `events` | `templates`,`stages`, drain3 tree | after catalog+stages |
| 3 | enrich | Enrichment | `templates` | `enrichments`, enrich-cache | after all triaged templates |
| 4 | vector | Retrieval | `templates`,`enrichments` | `<logfile>.vec` sidecar | after index built |
| 5 | analyze | Analysis + Agent | events/templates/enrich/stages/KB | `findings`,`kb_proposals`,`audit_log` | per finding |
| 6 | render | Interaction | `findings`,`stages`,`meta` | `<logfile>.report.md` | after file written |

Rules:
- Each phase reads `meta.last_phase_completed`; completed phases are skipped on resume (Storage §9 made visible by Interaction §6.1).
- A phase that fails fatally (Storage §12) aborts; `last_phase_completed` is *not* advanced; rerun resumes that phase from scratch (phases are idempotent via upserts — Storage Principle 4).
- `vector` is skippable (`--no-vector`); the pipeline records it as skipped, chat later degrades (Retrieval §6.4). Skipped ≠ completed: a later run without `--no-vector` builds it.
- **DECISION (preflight content):** phase 0 verifies — config validates, every model named in `[llm]`/`[llm.per_layer]` answers a trivial Ollama ping, output dir is writable, and (if DB exists) `schema_version` ≤ code and `logfile_sha256` matches or `--force` given. Any failure exits before phase 1. This is the concrete form of Principle 6 and absorbs audit A2's "state the file-immutable assumption" — see §8.

---

## 5. The LLM Client Abstraction (nobody owned this)

Every LLM-touching doc assumed "an Ollama client." None specified the interface, where retry/timeout lives, or how per-layer model routing works. Owned here.

### 5.1 Interface

```python
class LLMClient(Protocol):
    def complete(self, *, layer: str, prompt: str,
                 json_mode: bool, max_tokens: int) -> LLMResult: ...

@dataclass
class LLMResult:
    text: str
    model: str            # the model actually used (post per-layer resolution)
    latency_s: float
    ok: bool
    error: str | None     # set when ok=False (timeout, unreachable, etc.)
```

- `layer` drives per-layer model resolution: `[llm.per_layer].get(layer, default_model)`. This is the single mechanism behind audit A1 / Interaction §9.2 — resolution is *here*, layers just pass their name.
- Retry/timeout/backoff live **in the client**, not scattered across layers. Layers handle *semantic* failure (bad JSON ⇒ retry with stricter prompt — their concern); the client handles *transport* failure (timeout, connection ⇒ `max_retries`). This is the clean split the Enrichment/Analysis failure tables assumed but didn't locate.
- `json_mode=True` uses Ollama's structured-output where the resolved model supports it (the mitigation flagged in audit A6).

### 5.2 Cache interaction

Enrichment cache (keyed incl. model) and finding cache (G2) are consulted **by their layers, before calling the client** — the client itself is cache-unaware (single responsibility). DECISION (G2 wiring): the **analyze phase** checks the finding cache per target *before* building the analysis prompt; hit ⇒ skip the LLM call, emit `finding_cache_hit` audit, reuse. Miss ⇒ normal Analysis §4–8. `--force` bypasses. This is the missing "who consults G2 when" — it's the analyze phase, pre-prompt.

### 5.3 Offline / model-missing

Preflight (§4) already failed the run if a configured model is unreachable. If the service dies *mid-run*, the client returns `ok=False`; layers degrade per their own failure tables (Enrichment §10, Analysis §12, Retrieval §13). The client never crashes the process — only Storage IO does (universal rule).

---

## 6. Operational Logging (distinct from the audit log)

The audit log is *the agent's decisions, in the DB, for the user* (Agent §6). Operational logging is *the program's behavior, to stderr/file, for the developer/operator*. Different audience, different sink, never conflated.

- Standard levels; `[logging]` config. Default `info` to stderr.
- info: phase starts/ends, durations, cache hit-rates, model used per layer.
- debug: per-LLM-call latencies, retrieval signal counts, prompt token sizes.
- Never logs prompt *contents* at info (may contain proprietary design data); debug may, with a `[logging].redact_prompts=true` default — DECISION, because EDA logs are customer-confidential and operational logs are the likeliest accidental exfiltration path. This is a quiet but real consequence of the domain.
- Operational logging must not duplicate audit events; if it's a decision the user should see, it belongs in the audit log, not stderr.

---

## 7. Resolving the Remaining Flagged Gaps

Every still-open item, decided:

### 7.1 `continue` command scope (Interaction §9.1)

**DECISION: `continue` is v1; it requires v1 queue persistence — and we add exactly that, minimally.** Rationale: Agent §4.3 called queue-persistence "v2," but Interaction already exposes `continue` and budget-exhaustion is *expected* on large logs (the budgets are deliberately tight). A tool that says "budget exhausted, 14 items skipped" with no way to resume is a poor experience for the primary use case. The minimal v1 form: at analyze-phase end, if the agent queue is non-empty, serialize remaining `Target`s to a `pending_targets` table (episodic DB). `continue` reloads them and runs only the analyze phase. This is small, contained, and doesn't require the full v2 streaming work. *Overridable:* if you'd rather keep v1 lean, the alternative is `continue` is removed from v1 Interaction §3.5 and budget-exhausted runs simply re-`analyze` (wasteful but zero new code).

### 7.2 Per-layer model selection (audit A1 / Interaction §9.2)

**RESOLVED in §3.2 + §5.1.** `[llm.per_layer]`, empty by default (everything = `default_model`), resolution in the client by `layer` name. Cache isolation already holds (keys include model). No further work.

### 7.3 `--json` schema stability (Interaction §9.3)

**DECISION: `--json` output is guaranteed stable within a `schema_version` (Storage §8).** A `schema_version` bump *may* break `--json` consumers; within a version it will not. The JSON carries `"schema_version": N` so CI consumers can assert. This ties the machine-output contract to the already-versioned DB schema rather than inventing a second versioning scheme.

### 7.4 Session file lifecycle (Interaction §9.4)

**DECISION: sessions are capped, not garbage-collected.** `~/.logagent/sessions/` keeps the most recent `[knowledge_base]`-adjacent setting `max_sessions = 50` (configurable); on save, oldest beyond the cap are deleted. No age-based expiry (a user's saved investigation shouldn't vanish because it's old). `logagent clean --sessions` clears all. Minimal, predictable, no surprise data loss within the cap.

### 7.5 Audit A2 — file immutable during analysis

**DECISION: stated and enforced.** The system assumes the logfile is complete and immutable for the run's duration. Preflight (§4) records `logfile_sha256`; **render phase re-hashes and warns if it changed mid-run** ("logfile modified during analysis; results may be inconsistent — rerun with --force"). Live tail-following is an explicit v2 non-goal. This is the concrete home audit A2 asked for and never got.

### 7.6 Audit A5 / A6 — pre-code spikes

Not specs but tasks; Orchestration owns "what must be verified before coding." See §9.

---

## 8. Assumptions, Stated (closing the audit's loose assumptions)

The first audit listed unstated assumptions. Each now has a home; the two that were never placed are placed here:

- **A2 (file immutable):** §7.5. ✓
- **A3 (English-only):** belongs in Parser §1; carried as a build-time note. Re-stated here for completeness: all parsers assume English tool output (universally true for Cadence/Synopsys).
- **A1, A4, A5, A6:** resolved/scheduled (§7.2, Clustering's None-handling, §9).

No unstated assumption from the first audit remains unplaced.

---

## 9. Pre-Code Verification Spikes (must pass before implementation)

Orchestration owns the gate between "design done" and "write code." Three spikes, each with a pass bar:

1. **Drain3 cluster-ID stability (audit A5).** Feed a representative log twice through Drain3 with persistence; assert cluster IDs for unchanged templates are stable across `add_log_message` calls and across reload. *Pass bar:* IDs stable, or we switch to template-string-hash IDs (Clustering §13 open question 2 fallback). **Blocks Clustering implementation.**
2. **Small-model JSON validity (audit A6).** Run the v1 Enrichment and Analysis prompts against `qwen2.5:7b-instruct`, `llama3.2:3b`, `phi3:mini` on 50 real-ish templates each. *Pass bar:* ≥ 80% valid JSON with `json_mode`, or that model is dropped from the supported set. **Blocks Enrichment/Analysis implementation.**
3. **Throughput sanity.** Parser+Clustering on a synthetic multi-GB log. *Pass bar:* ≥ 100k events/sec combined (the floor the Parser/Clustering/Storage docs all assumed). If missed, decide: optimize, or relax the documented target. **Blocks performance acceptance, not functional start.**

Spikes 1 and 2 are hard gates. The design is provisional on them; this is stated honestly rather than assuming the design's numbers are achievable.

---

## 10. Build / Test / CI Structure

The home for cross-cutting test guarantees other docs asserted but didn't place:

- **"No raw SQL outside storage"** (Storage §15): a CI grep/AST check. Lives here.
- **Byte-stable report** (Analysis §10.1, Interaction §6.2): golden-file test, fixed finding set → fixed bytes. Here.
- **Provisional carries no confidence cue** (KB §13 / Retrieval §16 / Interaction §11): one shared test asserted from all three layers' fixtures. Here, as the shared owner.
- **Per-layer unit isolation:** every layer testable with injected fakes (the DI of §2 Principle 3 makes this possible; CI enforces no layer imports another layer's internals, only its published dataclasses/DAO).
- **Schema-migration tests** (Storage §8): old-version DB → migrate → invariants hold.
- Pipeline integration test: a fixture Innovus log end-to-end, parse→render, asserting phase order, resume behavior (kill mid-enrich, rerun, assert resumes at enrich), and DB-collision refusal.

CI ordering: lint → per-layer unit → cross-layer contract tests → spikes 1&2 (as gating jobs) → integration. Spike 3 is a non-gating perf job.

---

## 11. What Is Explicitly v2 (named, not assumed)

Honest scoping. These were touched across docs and are *deliberately* out of v1:

- Streaming across pipeline phases (v1 is strictly sequential, §4).
- Multi-tool flow detection mid-file (Parser flagged; v1 = single-tool-per-file with generic fallback).
- Cross-run / multi-DB retrieval (Retrieval §15 Q3).
- Self-correcting / multi-step planning agent (Agent §4.1).
- `needs_more_context` LLM follow-up in Analysis (cut in the audit decisions; v2 candidate).
- Auto-promotion of provisional KB entries (KB §12 Q1).
- Live log tail-following (§7.5).
- Structured/parseable `suggested_actions`, HTML/JIRA export (Analysis §10.4 / §15 Q4).

Each is a deliberate cut with a known home, not an oversight.

---

## 12. Interaction With Other Layers

| Layer | Orchestration's relationship |
|---|---|
| All | Constructs each with injected config + DAOs + LLM client; owns nothing of their logic. |
| Storage | Drives phase sequence against `meta.last_phase_completed`; owns preflight schema/sha256 checks. |
| LLM-touching (Enrich/Analysis/Retrieval/Agent) | Provides the §5 client; owns per-layer model resolution and transport retry. |
| Interaction | Resolves its four §9 gaps (§7.1–7.4); provides config behind every flag. |
| Agent | Provides budgets; owns the §7.1 pending-target persistence enabling `continue`. |

---

## 13. Open Questions

Deliberately few — this is the closing doc; most questions were forced to DECISIONs above.

1. **`continue` v1 scope (§7.1)** — flagged as overridable. Confirm: minimal queue persistence in v1, or cut `continue` to v2? *Recommendation: keep (tight budgets make resume a primary-path need).*
2. **Spike pass bars (§9)** — are 80% JSON-validity / 100k eps the right gates, or stricter/looser? *Recommendation: as stated; they match the numbers every prior doc assumed.*
3. **`redact_prompts=true` default (§6)** — confirm confidential-domain default is acceptable even though it makes debug logs less useful. *Recommendation: keep redaction default-on; EDA logs are customer-confidential.*

---

## 14. Acceptance Criteria

The Orchestration layer — and with it, the v1 design — is "done" when:

- [ ] One unified config loads with documented precedence; invalid config fails preflight with a specific message.
- [ ] §3.3 collisions resolved in code: `high_volume_threshold` single-sourced; per-model working-memory budget single-sourced.
- [ ] Preflight (§4 phase 0) verifies config, model pings, disk, schema/sha256 before any parsing.
- [ ] Pipeline runs the §4 phase table in order; resume skips completed phases; kill-mid-enrich → rerun resumes at enrich (integration test).
- [ ] `LLMClient` implemented; per-layer model resolution by `layer` name; transport retry in client, semantic retry in layers.
- [ ] Finding cache (G2) consulted by analyze phase pre-prompt; `--force` bypasses; hit emits audit event.
- [ ] Operational logging separate from audit log; `redact_prompts` default-on.
- [ ] All §7 gaps resolved in code as decided (or per your overrides): `continue`+pending_targets, per-layer models, `--json` schema_version stability, session cap, mid-run logfile-change warning.
- [ ] No unstated assumption from the first audit remains unplaced (§8).
- [ ] Spikes 1 & 2 (§9) pass, or supported-model/ID-strategy adjusted accordingly — design explicitly provisional on these.
- [ ] §10 cross-cutting tests exist and gate CI in the stated order.
- [ ] §11 v2 list is the authoritative scope boundary; nothing on it is implemented in v1.
