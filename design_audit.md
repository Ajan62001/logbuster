# Log Agent — Design Audit (5 docs reviewed)

**Status:** Audit pass v0.1 — **resolved 2026-05-16** against the implemented code (see Part 0).
**Reviewed:** Parser, Clustering, Enrichment, Analysis. *(The "Agent & Memory" doc was listed as reviewed but **does not exist** — see Part 0 / R-meta.)*
**Purpose:** Find contradictions, gaps, and unstated assumptions. Originally framed as a *pre-code* pass; by the time it was actioned the Parser/Clustering/Enrichment/Analysis layers were implemented (228 passing tests), which changed several conclusions.

This is a critical-eye pass. I'm looking for things that are wrong, vague, or missing — not patting our designs on the back. If I find an issue, I propose a fix; if I'm uncertain, I flag it for your decision.

---

## Part 0 — Resolution (audit-of-the-audit, 2026-05-16)

The audit was verified item-by-item against the actual code/docs before anything was changed. Two findings of the audit were themselves wrong; they are corrected here so this document is trustworthy as the record.

### R-meta. The "Agent & Memory" doc does not exist

The header claims five docs were reviewed and the body cites "Agent doc §2.3 / §3 / §4.2 / §5.5 / §6" throughout. **There is no `agent_design.md` / `memory_design.md`** (confirmed: only parser/clustering/enrichment/analysis docs exist; the Agent & Memory doc is unwritten). Consequences:

- **C2 is not a fixable contradiction.** One side of it (Agent doc §2.3/§5.5) is phantom; the analysis side (`analysis_design.md` §14, "never writes to semantic memory directly… handled by KB management commands") is real and self-consistent. C2 is reclassified as an **open requirement for the unwritten Agent & Memory doc**, not a doc edit.
- **R2 is mis-attributed.** `Finding` is not in an "Agent doc §3" — it lives in `analysis/schema.py`, owned provisionally by the Analysis layer. R2 is a forward design question for the Agent doc.
- Parts of **G1/G3** ("how does the agent know phases are done", "chat-mode audit") likewise cannot be resolved until the Agent/Orchestration docs exist; they remain valid forward constraints.

### C1's recommended fix was inverted (would have caused a regression)

The audit recommended *adding* `UNKNOWN` to the enrichment severity allowed-values. The code deliberately **excludes** it: `ALLOWED_SEVERITIES = frozenset(s.value for s in Severity if s is not Severity.UNKNOWN)` — "a parser-only sentinel; the LLM must commit to a real severity." Applying the audit verbatim would have let the model echo `UNKNOWN`, defeating that design intent. The **real** inconsistency was doc-internal: `enrichment_design.md:93` referenced the full enum while `:198` (and the code) correctly list the six committed values. **Correct fix applied:** `enrichment_design.md:93` tightened to reference `ALLOWED_SEVERITIES` (Severity minus `UNKNOWN`). No code change.

### Decisions taken and changes made

| Item | Decision | Status |
|---|---|---|
| **C1** | Inverted in audit; apply the *opposite* fix | ✅ Done — `enrichment_design.md:93` tightened |
| **C2** | Not fixable now (phantom doc) | ↪ Reclassified as Agent & Memory doc requirement |
| **C3** | **Wire `parser_confidence` into analysis confidence** | ✅ Done — `+1` band when all primary evidence parses above `parser_confidence_min` (0.7); `confidence.py`/`context.py`/`layer.py`, doc §6.1/§11, tests |
| **R2** | **Defer to Agent doc** | ↪ `priority_score` recorded as a required `Finding` field for when the Agent loop (its producer) is designed; no speculative schema bump |
| **R3** | **Keep, default on** | ✅ No change — feature is bounded (§9.2 ceiling, depth-2) and tested; audit's pre-code "drop to shrink scope" is obsolete now that working tested code exists |
| **R4** | **Make it configurable** | ✅ Done — `apply_backing_cap`: confidence ≤ LOW unless `kb_match`/`msg_id_known`; `require_backing_above_low` (default on); doc §6.2/§11, tests |
| **A2** | State file-immutable assumption | ✅ Done — `parser_design.md` §1 Assumptions |
| **A3** | State English-only assumption | ✅ Done — `parser_design.md` §1 Assumptions |

`analysis_design.md` §6.1/§6.2/§11 were updated in the same pass so the doc matches the implemented confidence rule (avoiding exactly the doc/code drift this audit exists to catch). Full suite green (228 passed) after the changes.

The original analysis below is **preserved unedited** for history; where Part 0 supersedes it, Part 0 wins.

---

## Part 1 — Summary Verdict

The five docs are largely coherent and the layering holds up. There are **no fatal contradictions**. There are, however:

- **3 hard contradictions** that need resolution before code
- **6 unstated assumptions** that should be made explicit  
- **5 gaps** where a downstream layer will need something we haven't specified
- **4 design choices worth revisiting** in light of how later docs turned out

I'll go through each category in priority order.

---

## Part 2 — Hard Contradictions (must fix)

### C1. The `Severity` enum is defined twice, slightly differently

**Parser doc §2** defines:
```
FATAL, ERROR, WARN, INFO, NOTE, DEBUG, UNKNOWN
```

**Enrichment doc §6.2** (in the prompt) says:
```
"severity": one of ["FATAL", "ERROR", "WARN", "INFO", "NOTE", "DEBUG"]
```

UNKNOWN is missing from the enrichment prompt's allowed values. If the LLM looks at a template the parser marked UNKNOWN and decides it really is uncertain, it has no valid value to return.

**Fix:** Add `"UNKNOWN"` to the enrichment prompt's allowed severity values, with a clarifying note: "use UNKNOWN only when the template is so ambiguous that no severity applies, e.g. a banner line."

**Severity:** Low impact (rarely triggered) but a real bug. Easy fix.

---

### C2. Conflicting rules on what an LLM can write to memory

**Agent doc §2.3** is strict: "the LLM cannot write directly to semantic memory. All entries must pass through human review or be flagged as `provisional: true` until reviewed."

**Analysis doc §14** says: "This layer never writes to semantic memory directly. KB enrichment proposals from chat are handled by the Knowledge Base management commands, not this layer."

**But Agent doc §5.5** (seed_unknown_message_ids) says: "the agent can ask the LLM to hypothesize a meaning, and the result is queued for human review before being added to semantic memory."

So who actually queues the human-review item? The agent doc says "the agent does it." The analysis doc says "not this layer." There's no other layer between them that could do it.

**Fix:** Specify that the Analysis layer, when it produces a finding for an unknown message ID, *also* writes a `provisional` KB entry to a review queue. The KB management commands then let a human approve/reject. Update analysis doc §14 to acknowledge this single write path.

**Severity:** Medium. Without this fix, the "agent grows the KB over time" promise has nowhere to live.

---

### C3. `parser_confidence` exists but is never used

**Parser doc §2** defines `parser_confidence: float` in the Event schema.

**No other doc references it.** Not Clustering, not Enrichment, not Analysis. It's a field nobody reads.

Either:
- (a) Some layer should use it (probably Analysis, to weight evidence)
- (b) It's dead weight and should be removed
- (c) It's meant for debugging only, in which case the parser doc should say so

**Fix:** Choose one. My recommendation is (a) — Analysis layer §6.1 confidence rule should include `if all primary_evidence has parser_confidence > 0.7: score += 1`. This makes parser confidence actually matter and lets generic-parser findings be appropriately downweighted.

**Severity:** Medium. Not a bug today but a sign of design debt.

---

## Part 3 — Unstated Assumptions (should make explicit)

### A1. We assume a single LLM model per run

Every doc references "the model" singular. But:
- Enrichment is a classification task suited to small fast models.
- Analysis is a reasoning task that benefits from larger models.
- Chat is interactive and needs low latency.

Real systems often use different models per task. Our config has one `[llm]` block per layer, which technically allows it, but no doc says "you can use different models for different layers" or addresses how that affects caching (the cache is keyed by model name — different models → different caches, fine).

**Action:** Add a one-paragraph note to the Orchestration doc (when we write it) that explicitly allows per-layer model selection, and confirms cache isolation works correctly across this.

---

### A2. We assume the log file is immutable during analysis

Multi-GB log files get parsed top-to-bottom in a streaming pass. If a running tool is appending to the file while we read, we'll either see truncation or read incomplete events at the boundary.

**Action:** State explicitly somewhere (Parser doc §9 or Orchestration) that the file is assumed to be complete and immutable at the start of analysis. If we want to support "live" tail-following later, that's a v2 feature requiring different design.

---

### A3. We assume English-only log content

Mentioned in passing in Enrichment open questions (§13.1) but not elsewhere. The Innovus parser regexes (and the generic severity keyword scan) all assume English keywords. EDA tools localized to other languages would silently fail to be parsed correctly.

**Action:** State this assumption in Parser doc §1 (Design Principles). In practice EDA tools always output English; explicit acknowledgment is enough.

---

### A4. We assume timestamps when present are useful

Several docs reference `timestamp` and `time_span_seconds`. But many EDA logs *don't include timestamps on every line* — Innovus often prints a session start time once and then untimestamped output. Drain3 doesn't care, but the Clustering doc's `first_seen` / `last_seen` / `time_span_seconds` will be `None` for most templates.

**Action:** Be explicit in Clustering doc that timestamp-derived fields are commonly `None` and downstream layers must handle this. Already roughly stated but worth strengthening.

---

### A5. We assume Drain3 produces stable cluster IDs within a tree

Clustering doc §3 says we wrap Drain3 IDs with a "stable" global ID. But Drain3's internal IDs *can* change if clusters are merged during processing. We need to verify this empirically or use Drain3's published documentation to confirm cluster ID stability across `add_log_message` calls.

**Action:** Add a verification task to Clustering acceptance criteria. If Drain3 IDs aren't stable, we need a different ID strategy (e.g. hash of the final template string).

---

### A6. We assume the LLM honors structured output instructions

Enrichment doc §5 and Analysis doc §5 both ask for JSON. Real small models comply maybe 90-95% of the time with good prompting. We have validation and retries, but we haven't tested whether our specific target models (qwen2.5:7b, llama3.2:3b, phi3:mini) reliably produce parseable JSON.

**Action:** Before any code, plan a small empirical test: feed the v1 prompts to each candidate model with 50 real-ish templates and measure JSON validity rate. If a model is below 80%, either drop it or use a structured-output mode (Ollama supports `format: "json"` for some models — worth checking).

---

## Part 4 — Gaps (downstream layer will need this; nobody specifies it)

### G1. How does the agent know parsing/clustering/enrichment are done?

The Agent doc's loop starts by querying episodic memory for seeds. But:
- The parser produces events streamingly.
- Clustering happens inline.
- Enrichment happens... when, exactly?

If the agent loop runs before enrichment is done, seeds based on `is_root_cause_indicator` will be empty. If it runs before clustering is done, there's no template catalog yet.

**Gap:** No doc specifies the **pipeline ordering**. Is it strictly sequential (parse → cluster → enrich → analyze)? Can analyze start while enrichment is still running? Does the user wait for everything?

**Suggested fix:** State explicitly in the Orchestration doc that v1 is **strictly sequential**: full parse → full clustering → full enrichment → analysis. Streaming all the way through is a v2 optimization. This is fine because the user runs `logagent analyze` and waits for one report.

---

### G2. The `Finding` schema references `prompt_hash` for caching, but no doc specifies how finding caching actually works

Agent doc §3 includes `prompt_hash` in the Finding schema. Analysis doc §13 (open question 1) says caching is tentative. No doc commits to the caching behavior.

**Gap:** Should re-running analysis on the same log skip the LLM calls entirely if findings exist with matching prompt hashes?

**Suggested fix:** Decide in the Orchestration doc. My recommendation: yes, cache findings, default TTL 7 days, invalidated by `--force` or changes to `prompt_version` or model.

---

### G3. No spec for how the audit log surfaces in chat mode

Agent doc §6 says there's a `logagent audit run.log.db` command. But the audit log itself is heavily focused on the batch agent loop. Chat-mode interactions also need audit trail (Analysis doc audit events apply, but the chat layer has its own retrievals).

**Gap:** Does each chat turn write to the same audit log? Separate audit?

**Suggested fix:** Same audit log, with `session_id` added to each chat-mode entry. The Retrieval and Interaction docs (when written) need to commit to this.

---

### G4. No spec for what happens when the user runs `analyze` on a `.db` that already exists

Two scenarios:
- User re-runs analysis on the same log → reuse `.db`, optionally re-run findings.
- User analyzed log A, then runs `analyze log_B.log` where `log_B.log.db` is from a stale older run on the same path.

**Gap:** The Orchestration doc will need to specify how DB collisions are handled. Overwrite? Append? Refuse and require `--force`? Detect mismatch by hashing the log file?

**Suggested fix:** Default behavior is "if the DB exists and references the same log file (hash check), reuse it and skip done phases. If hashes differ, refuse and ask for `--force`." This belongs in Orchestration.

---

### G5. The `stages` table referenced by Analysis is never specified

Analysis doc §4.2 step 4 says "Gather stage summary: Counts of events/templates/severities in this stage, First warning in stage, Stage start and end lines."

This implies a `stages` table or computed view. No doc creates it.

**Gap:** Storage layer doc will need a `stages` table that Analysis queries.

**Suggested fix:** Add `stages` table to the Storage layer doc. Probably populated by the parser-driven section detection plus a finalize step from the Clustering layer.

---

## Part 5 — Design Choices Worth Revisiting

### R1. Per-tool Drain3 trees may be too aggressive a separation

Clustering doc §2 principle 2: "One tree per tool." This is correct for cluster *quality*, but it has a downside: when the same template (e.g. `Cannot open file <PATH>`) appears in both an Innovus and a generic-parsed log, we get two unrelated cluster IDs and two enrichment calls.

**Question:** Is the cost (some duplicated enrichment work) worth the benefit (cleaner clusters)?

**My current take:** Yes, keep per-tool trees. But this is worth a one-line acknowledgment in the Clustering doc that there's a tradeoff here, and a v2 note that we could add cross-tool template similarity later.

---

### R2. The agent loop has no notion of priority among findings *after* they're created

The Agent doc §4.2 has priority scoring for *targets* in the queue. But once findings exist, the report renderer (Analysis §10) orders them by severity → stage → finding_id. The original priority that brought the target into the queue is lost.

**Question:** Should findings retain a priority score so the report can be ordered by "most worth your attention"?

**My current take:** Yes — add a `priority_score: float` field to the Finding schema (Agent doc §3) that captures the target's queue priority at the time of investigation. Report ordering can then use it for tie-breaking after severity.

---

### R3. Limited tool-use in Analysis (one round of `needs_more_context`) is the most complex feature in v1

Analysis doc §7 introduces a feature where the LLM can request one follow-up retrieval. This is the only part of the system that's truly "agentic" in the LLM-loop sense, and it adds:
- A second LLM call per finding (when triggered)
- Branching logic in validation
- An audit event
- A config flag to disable

**Question:** Is this complexity earning its keep in v1?

**My current take:** Lean toward removing it from v1. The hand-rolled context-construction algorithm in §4.2 should produce good enough context most of the time. If we find users routinely need more context, add this in v2. Removing it shrinks Analysis doc by ~10% and removes the only feature where a single LLM "thinks across" two prompts.

**Decision needed:** Keep or drop for v1?

---

### R4. The confidence computation rule may be too generous on LLM self-rating

Analysis doc §6.1:
- LLM "high" → +2
- KB match → +2
- Evidence count ≥ 3 → +2

This means an LLM that confidently bullshits with a hallucinated 3+ supporting events can reach `score = 4` (medium) without any KB backing. We strip phantom events, but only after the LLM produces them.

**Question:** Should we require *at least one of {KB match, msg_id_known}* for confidence above LOW?

**My current take:** Yes — add a hard rule: "confidence cannot exceed LOW unless at least one of `kb_match` or `msg_id_known` is true." This is a stricter version of what we have. Costs nothing; protects against the most common overconfidence failure.

---

## Part 6 — Things We Got Right (worth noting for stability)

Quick positive checks — these are good design decisions worth keeping invariant:

- **The Event/Template/Enrichment/Finding schema progression** has clean separation of concerns. Each layer adds its own dataclass; nothing is mutated across layers.
- **The "skipped is visible" principle** for enrichments (also adopted for findings via `status` and the audit log) makes silent absence impossible.
- **Per-layer config blocks** keep tunables discoverable and avoid magic constants in code.
- **Deterministic report rendering** is the right call given LLM unreliability.
- **The "loop is the agent, LLM is the reasoner" framing** has held up across all five docs without contradiction.
- **The five-type memory taxonomy** has been referenced consistently and not collapsed back into "just SQL."

---

## Part 7 — Action Items

Sorted by priority. Each is a small change or decision.

**Statuses below reflect the Part 0 resolution (2026-05-16).** The "Action" column is the audit's *original* proposal, kept verbatim; read it together with "Status".

| # | Action (as originally proposed) | Status |
|---|---|---|
| 1 | Fix C1: add UNKNOWN to enrichment severity values | ⚠️ **Inverted** — opposite fix applied (Part 0 / C1) |
| 2 | Fix C2: specify where provisional KB entries get written | ↪ Deferred — depends on phantom Agent doc (Part 0 / R-meta) |
| 3 | Decide C3: parser_confidence — use it or remove it | ✅ **Wired in** (Part 0 / C3) |
| 4 | Decide R3: keep or drop `needs_more_context` for v1 | ✅ **Kept, default on** (Part 0 / R3) |
| 5 | Decide R4: strengthen confidence rule | ✅ **Done, configurable** (Part 0 / R4) |
| 6 | Decide R2: add `priority_score` to Finding schema | ↪ Deferred to Agent doc (Part 0 / R2) |
| 7 | Fix A2: state file-immutable assumption | ✅ Done — Parser §1 Assumptions |
| 8 | Fix A3: state English-only assumption | ✅ Done — Parser §1 Assumptions |
| 9 | Plan A6: empirical JSON-validity test for target models | ◻ Open — still a useful pre-deploy spike |
| 10 | Verify A5: confirm Drain3 cluster ID stability | ✅ Settled in code — clustering wraps Drain3 IDs with a stable global ID; `FallbackMiner` is hash-based (clustering_design §3 / §12) |
| 11 | G1: commit to sequential pipeline in Orchestration | ◻ Open — constraint for the (unwritten) Orchestration doc |
| 12 | G2: commit to finding caching behavior | ◻ Open — Orchestration doc |
| 13 | G3: chat-mode audit handling | ◻ Open — Retrieval/Interaction docs |
| 14 | G4: db-collision handling | ◻ Open — Orchestration doc |
| 15 | G5: add `stages` table | ◻ Open — Storage doc (Analysis already consumes a stage summary via the `EpisodicMemory` ABC) |

Items 1–8 are resolved (see Part 0). Items 9, 11–15 remain valid forward constraints for the not-yet-written Storage / Orchestration / Retrieval / Interaction / Agent & Memory docs. Item 10 is satisfied by the existing clustering implementation.

---

## Part 8 — Recommended Next Step

Before writing the Storage doc:

1. Apply the four trivial fixes (1, 2, 7, 8) directly to the existing locked docs.
2. Decide the four open decisions (3, 4, 5, 6) — these are quick if discussed.
3. Then write Storage with G5 already in mind, and Orchestration with G1, G2, G4 already specified.

This way the remaining docs don't accumulate the same kind of cross-doc drift we just caught.
