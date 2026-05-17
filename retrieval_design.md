# Log Agent — Retrieval Layer Design

**Status:** Draft v0.1
**Scope:** How a free-form chat question becomes a bounded, relevant context for the LLM. Question→intent translation, the three retrieval signals and their fusion, the vector index (resolving Storage §14.2), conversational-memory integration, provisional-KB handling, and the chat-mode audit trail (resolving audit G3).
**Already locked elsewhere:** chat-mode single-iteration loop (Agent §7); episodic/semantic schema + DAO (Storage §4–7); provisional = zero confidence bonus, display-only (KB §4.2, just locked); `audit_log.session_id` exists (Storage §4.8).
**Out of scope:** the chat REPL UX, slash commands, rendering (Interaction doc); the answer-generation prompt belongs to chat but is sketched here only where it constrains retrieval.
**Goal:** Solve the one genuinely underconstrained problem left — ranking relevance under uncertainty within a tiny token budget.

---

## 1. The Core Problem

Analysis had it easy: a *known* target, so context assembly (Analysis §4.2) could be a deterministic windowing algorithm. Retrieval has an *unknown* target — whatever the user meant by "why did routing blow up?" — and the same ~5500-token budget. More search surface, identical shelf space, and the relevance signals disagree.

So Retrieval cannot be purely deterministic the way Analysis's context builder was. It must *rank under uncertainty*. But — consistent with the decision to cut Analysis's `needs_more_context` — it must do so **without an open LLM reasoning loop**. The design threads this needle: one bounded, optional LLM call for *intent parsing only*, then everything downstream is deterministic ranking and fusion.

---

## 2. Design Principles

1. **Retrieve over templates and structured rows, not raw lines.** Same principle that protects the LLM everywhere else: the corpus is the template catalog + structured event metadata + KB, not millions of raw log lines.
2. **One bounded LLM call, for intent only.** The LLM may translate the question into structured intent. It does **not** iteratively search, re-query, or "think across" retrievals. (Consistency with the cut of Analysis §7.)
3. **Three signals, explicitly fused.** Keyword/SQL, vector similarity, structured filters. Combined by a defined scoring function, never a naive union.
4. **The budget is sacred.** Retrieval emits a context that *provably* fits the chat working-memory budget. Truncation order is specified, not incidental.
5. **Provisional KB is display-only.** Locked decision: provisional entries may appear in context (clearly marked) but never affect any confidence the answer expresses.
6. **Conversational memory is first-class.** Follow-ups resolve against the prior turn's retrieved IDs (Agent §2.5 contract), made concrete here.
7. **Honest emptiness.** If the log can't answer the question, the context says so explicitly rather than padding with weak matches that invite hallucination.

---

## 3. The Pipeline

```
user question + session history
        │
        ▼
[1] INTENT PARSE  (heuristic first; one bounded LLM call only if ambiguous)
        │   → StructuredIntent {filters, keywords, focus, is_followup}
        ▼
[2] FOLLOWUP RESOLUTION  (if is_followup: pull prior turn's retrieved IDs)
        │
        ▼
[3] THREE SIGNALS  (run in parallel, each returns ranked candidates)
        ├── SQL/keyword over events+templates
        ├── vector similarity over template embeddings
        └── structured filters (stage/severity/time/msg_id)
        │
        ▼
[4] FUSION  (weighted reciprocal-rank fusion → single ranked list)
        │
        ▼
[5] KB ENRICHMENT  (attach KB entries for matched message_ids; mark provisional)
        │
        ▼
[6] BUDGETED ASSEMBLY  (fill the context to budget, specified truncation order)
        │
        ▼
[7] AUDIT  (emit chat-mode audit events with session_id)
        │
        ▼
RetrievedContext  →  chat answer-generation (Interaction doc)
```

Steps 2–7 are fully deterministic. Step 1 is heuristic-first with a *single* optional LLM call. Nothing loops.

---

## 4. Step 1 — Intent Parsing

Translate the natural-language question into:

```python
@dataclass
class StructuredIntent:
    keywords: list[str]              # content terms for SQL/keyword + vector
    stage: str | None                # if the question names a stage
    severity_floor: str | None       # "errors" → ERROR; "what failed" → ERROR
    message_id: str | None           # if the question cites one literally
    time_hint: str | None            # "at the start", "before the crash"
    focus: str                       # one-line normalized restatement
    is_followup: bool                # refers to the previous turn?
    unanswerable_from_log: bool      # asks for something logs don't contain
```

### 4.1 Heuristic-first

Most questions are parseable without the LLM:

- Stage names are a closed set (the `stages` table) — direct string match.
- "error/failed/crash" → `severity_floor = ERROR`; "warning" → WARN.
- A literal `[A-Z]+-\d+` token → `message_id`.
- "before/after/start/end/first/last" → `time_hint`.
- Pronouns/deixis with no new nouns ("tell me more", "what about that", "why?") → `is_followup = True`.
- Keywords = content words minus stopwords minus the above-consumed tokens.

### 4.2 The single optional LLM call

The LLM is invoked **only if** the heuristic parse is ambiguous: no stage, no message_id, no severity, and ≥ 6 content keywords (a vague, wordy question). Then one call returns the `StructuredIntent` as JSON. It does **not** retrieve, rank, or answer — pure translation. Validated against the dataclass; on failure, fall back to the heuristic parse (degraded but functional). Budgeted at ≤ 400 tokens in/out.

This is the entire LLM footprint of retrieval. Bounded, optional, non-looping — consistent with the rest of the system.

### 4.3 `unanswerable_from_log`

Set when the question asks for something logs structurally don't contain ("what's the gate count of the final netlist?", "is my floorplan good?"). Detected heuristically (asks for a metric/judgment with no error/event semantics) or by the LLM when invoked. When true, retrieval short-circuits to an honest empty context (§9) — we don't fish for weak matches to a question the log can't answer.

---

## 5. Step 3 — The Three Signals

Each signal independently returns a ranked list of candidate items. A *candidate* is a template (primary unit) or a specific event (when a question is line/instance-specific).

### 5.1 SQL / keyword signal

Over `events.body`, `templates.template_str`, `enrichments.description`. Tokenized LIKE / FTS match on `intent.keywords`. Ranked by match density × template `event_count` (a keyword hit on a 45k-occurrence template outranks a one-off). Cheap, precise, literal — weak on paraphrase.

### 5.2 Vector signal

Cosine similarity over **template embeddings** (see §6). Handles paraphrase ("blew up" ≈ "DRC violation cascade") the keyword signal misses. Ranked by similarity to the embedded `intent.focus`. Strong on semantics, weak on exact identifiers — the inverse of the keyword signal, which is why both exist.

### 5.3 Structured-filter signal

Pure metadata, no text matching: apply `stage`, `severity_floor`, `message_id`, `time_hint` against indexed columns (Storage's `idx_events_*`). Returns templates/events satisfying the filters, ranked by severity then count. This is the highest-precision signal when the question is specific ("errors in CTS") and empty when it's vague — again, complementary.

### 5.4 Why three

Each is strong exactly where the others are weak: keyword=literal, vector=semantic, structured=metadata. Fusion (next) exploits the complementarity instead of betting on one.

---

## 6. The Vector Index (resolves Storage §14.2)

### 6.1 What is embedded

**Template strings, optionally concatenated with their enrichment `description`** — never raw events. Rationale is the system-wide one: a 50M-line log is a few thousand templates; embedding templates is bounded and cheap, embedding events is neither. (Mirrors Clustering's "embed templates not lines".)

### 6.2 Storage location

A **sidecar** next to the episodic DB: `<logfile>.vec`. Storage §14.2 committed only that it'd be a sidecar, not inside `<logfile>.db`, so a corrupt index never risks episodic data. This doc fills it in: a small on-disk ANN structure (FAISS flat or hnswlib — exact choice is an implementation pick; the contract is "sidecar, rebuildable").

### 6.3 Build & lifecycle

- Built once at the end of the **enrich** phase (descriptions exist by then), before analysis. Strictly sequential, consistent with Storage's pipeline contract (G1).
- Fully rebuildable from `templates` + `enrichments` at any time — it is *procedural-flavored* (an accelerator), never a source of truth. Corrupt/missing → rebuild, never error out (matches Storage §12's "corrupt procedural cache → regenerate" stance).
- Embedding model is small and local (the design's `all-MiniLM-L6-v2`-class choice); model identity is recorded so a model change forces a rebuild (same discipline as the enrichment cache key).

### 6.4 Empty/disabled

If embeddings are disabled (config) or the index is absent and can't build (no embedding model), the vector signal yields nothing and fusion proceeds on the other two signals. Retrieval degrades, never fails — same philosophy as KB-empty in Analysis §12.

---

## 7. Step 4 — Fusion

Three ranked lists → one, via **weighted Reciprocal Rank Fusion (RRF)**:

```
score(item) = Σ_signal  w_signal / (k + rank_signal(item))
```

- `k = 60` (standard RRF constant; dampens the tyranny of any single #1).
- Default weights: `w_structured = 1.0`, `w_keyword = 0.8`, `w_vector = 0.7`. Structured leads because when it fires it's the most precise; vector trails because it's the most permissive (most prone to plausible-but-off matches on a small embedding model). All weights are config (§11).
- RRF chosen over score normalization because the three signals' raw scores are not commensurable (a SQL match-density, a cosine, a severity rank). RRF only needs *ranks*, sidestepping normalization entirely — the property that makes it the right tool here.

Output: a single ranked candidate list. De-duplicated (an item surfaced by multiple signals is merged, its fused score summed across them — multi-signal agreement is signal, and RRF rewards it naturally).

---

## 8. Steps 5–6 — KB Enrichment & Budgeted Assembly

### 8.1 KB attach

For candidates carrying a `message_id`, attach the KB entry via `SemanticDAO`. Verified and provisional entries are both attached **but tagged distinctly**. Provisional carries the `[provisional KB entry — unverified]` marker (KB §4.2) and a flag the answer-generation layer must honor: *provisional context may inform the answer's content but must not raise the answer's expressed confidence* — the locked zero-bonus decision, propagated to chat.

### 8.2 The budget split

Chat working-memory budget (Agent §2.1; ~5000 for the 7B-class default):

| Section | Budget | Truncation priority |
|---|---|---|
| System + answer-format instructions | 500 | never |
| Compacted conversation history (Agent §2.5) | 800 | 4th |
| The question (verbatim) | 150 | never |
| KB excerpts (verified first, then provisional) | 700 | 3rd |
| Top fused candidates (templates + key events) | 2200 | 2nd |
| Honest-gap note (§9) if applicable | 150 | never |
| Output reservation | 800 | — |

Smaller models shrink the **candidates** section first (it's the most compressible and the most noise-prone), exactly as Analysis §4.1 shrinks surrounding-events first. Consistent truncation philosophy across both context-builders.

### 8.3 Assembly algorithm

1. Place the fixed sections (system, question, output reservation).
2. Add KB excerpts: all *verified* matched entries first; *provisional* only if budget remains, always marked.
3. Fill candidates by fused-score order: each rendered as `T<id> [<sev> ×<count>] <template_str> — <description>`; attach 1–2 representative raw event lines only for the top 3 candidates (where concreteness most helps).
4. Add compacted history; if over budget, compact harder per Agent §2.5 (summarize oldest turns, keep recent 4 verbatim).
5. If still over: drop lowest-scored candidates until it fits. Never drop the question, system, KB-verified, or the honest-gap note.
6. Emit `RetrievedContext` with the final text **and** the list of every event/template/KB id that made it in — this id list is what conversational memory stores for follow-up resolution (§10).

---

## 9. Honest Emptiness

If fusion yields nothing above a relevance floor, or `unanswerable_from_log` is set, the context does **not** get padded with weak matches. Instead it carries an explicit machine-generated note, e.g.:

> No events in this log clearly match the question. The log covers stages {…}; the highest-severity issues found were {…}. The question may concern information this log does not contain.

This is deliberate: a small model handed weak, barely-relevant context will confabulate a confident answer. An explicit "the log doesn't show this" steers it to say so instead. Same instinct as Analysis's quality gates rejecting ungrounded findings — refuse to manufacture false grounding.

---

## 10. Conversational Memory Integration

Makes the Agent §2.5 contract concrete.

- Each turn, `RetrievedContext` reports its `retrieved_ids` (events, templates, KB). The Interaction layer stores `(role, content, ts, retrieved_ids)` per turn (Agent §2.5 shape).
- **Follow-up resolution (Step 2):** when Step 1 sets `is_followup`, retrieval *seeds* candidates from the previous turn's `retrieved_ids` before running the three signals, and biases fusion toward them (a +0.5 RRF weight contribution as a fourth pseudo-signal: "was relevant last turn"). "Tell me more about that" thus deterministically resolves to the prior turn's actual items — no LLM guessing what "that" meant.
- If `is_followup` but there is no prior turn (first message), the flag is cleared and retrieval proceeds normally.

---

## 11. Configuration

```toml
[retrieval]
relevance_floor = 0.02              # min fused score to include a candidate
top_candidates_max = 25             # hard cap pre-budget
representative_events_for_top_n = 3 # raw lines attached only for top N candidates

[retrieval.intent]
llm_disambiguation = true           # allow the one optional intent LLM call
ambiguity_keyword_threshold = 6     # ≥ this many residual keywords ⇒ ambiguous
intent_llm_token_budget = 400

[retrieval.fusion]
rrf_k = 60
w_structured = 1.0
w_keyword = 0.8
w_vector = 0.7
followup_pseudo_weight = 0.5

[retrieval.vector]
enabled = true
sidecar_suffix = ".vec"
embedding_model = "all-MiniLM-L6-v2"

[retrieval.budget]
history_tokens = 800
kb_tokens = 700
candidates_tokens = 2200
```

Per-layer model selection (audit A1) applies: the optional intent call may use a *different, smaller* model than analysis. Cache isolation already holds (keys include model name). Worth one explicit line in Orchestration.

---

## 12. Chat-Mode Audit Trail (resolves audit G3)

Every retrieval emits audit rows with `session_id` set (batch-mode analysis left it NULL; Storage §4.8). Event types, reusing the audit vocabulary:

| event_type | payload |
|---|---|
| `chat_turn_received` | session_id, question text |
| `intent_parsed` | heuristic-only or llm-assisted; the StructuredIntent |
| `retrieval_signals` | per-signal candidate counts |
| `retrieval_fused` | top-N fused ids + scores |
| `retrieval_empty` | set when honest-emptiness path taken |
| `context_assembled` | final token count, ids included, sections dropped |
| `chat_answer` | model, latency (answer-gen is Interaction's, but logged in the same session trail) |

`logagent audit --session <id>` (Interaction doc) filters on exactly this. G3 closed: one audit log, batch rows `session_id IS NULL`, chat rows stamped.

---

## 13. Failure Modes

| Failure | Handling |
|---|---|
| Intent LLM call fails/invalid | Fall back to heuristic parse; retrieval continues degraded. |
| Vector index missing/corrupt | Rebuild if possible; else proceed on keyword+structured (vector weight → 0). Never error. |
| All signals empty | Honest-emptiness context (§9). Not a failure. |
| Over budget after all truncation | Drop lowest candidates to the floor; if *still* over (pathological history), hard-compact history to a one-line summary. Question/system/verified-KB never dropped. |
| `is_followup` but no prior turn | Clear flag, retrieve fresh. |
| Question cites a message_id absent from the log | Structured signal empty for it; note in honest-gap that the ID doesn't appear. |
| Embedding model unavailable at build | Vector permanently disabled for the run; logged once, not per query. |
| Provisional KB entry is the only KB match | Included, marked; answer-gen instructed it cannot raise expressed confidence (locked decision). |

Same governing rule as every prior layer: **non-fatal degrades quality, never crashes; only storage/IO faults are fatal.**

---

## 14. Interaction With Other Layers

| Layer | Relationship |
|---|---|
| Storage | Reads events/templates/enrichments/stages via DAO; owns `<logfile>.vec` sidecar lifecycle; writes chat audit rows. |
| Knowledge Base | Reads via `SemanticDAO`; enforces provisional display-only / zero-confidence (locked). |
| Agent | Implements the §7 chat single-iteration contract; honors §2.5 conversational-memory shape. |
| Analysis | Independent; both are context-builders sharing truncation philosophy but not code paths (Analysis=known target/deterministic; Retrieval=unknown target/fused). |
| Interaction (next) | Consumes `RetrievedContext`, owns the REPL, answer-gen prompt, history storage, `audit --session`. |
| Orchestration (next) | Owns sequential build of the `.vec` sidecar in the phase order; per-layer model note (A1). |

---

## 15. Open Questions

1. **Hybrid candidate granularity.** Mostly templates, sometimes events — is the switch heuristic ("question names a line/instance ⇒ event-level") good enough? *Tentative:* yes for v1; revisit if instance-specific questions retrieve poorly.
2. **Re-rank fused list with the LLM?** Would help precision, but reintroduces an LLM reasoning step we deliberately cut. *Tentative:* no — consistency with the `needs_more_context` cut outweighs the precision gain in v1.
3. **Cross-run retrieval** ("did this error appear in last week's run too?"). Requires querying multiple episodic DBs. *Tentative:* out of scope v1; the per-DB design doesn't preclude it later.
4. **Embedding the question with conversation context** vs. question alone for the vector signal. *Tentative:* question alone in v1; context-aware embedding is a tuning item.

---

## 16. Acceptance Criteria

The Retrieval layer is "done" for v1 when:

- [ ] `StructuredIntent` implemented; heuristic parse handles stage/severity/msg_id/time/follow-up without the LLM.
- [ ] Optional intent LLM call fires *only* on the ambiguity condition (§4.2), validates, and falls back cleanly.
- [ ] All three signals implemented and independently testable.
- [ ] Vector sidecar `<logfile>.vec`: builds at enrich-phase end, rebuildable, never risks episodic data, degrades to absent gracefully.
- [ ] RRF fusion with configurable weights; multi-signal agreement provably boosts rank.
- [ ] Budgeted assembly provably fits the chat budget; truncation order matches §8.2; never drops question/system/verified-KB/gap-note.
- [ ] Provisional KB: appears marked, contributes content, provably contributes **zero** to any expressed confidence (locked decision; shared test with KB §13).
- [ ] Honest-emptiness path produces the explicit note instead of weak padding; `unanswerable_from_log` short-circuits to it.
- [ ] Follow-up resolution seeds from prior turn's `retrieved_ids`; "tell me more about that" resolves deterministically with no prior-turn → graceful fresh retrieve.
- [ ] Chat audit rows emit all §12 event types with `session_id` set (G3).
- [ ] All §13 failure modes have passing tests; only IO/storage faults are fatal.
