# Log Agent — Analysis Layer Design

**Status:** Draft v0.1
**Scope:** The Analysis layer — the RCA pipeline that consumes parsed events, templates, enrichments, and the knowledge base to produce structured `Finding` records and a human-readable report.
**Out of scope:** The `Finding` schema itself (defined in the Agent & Memory doc). The agent control loop (Agent doc). Storage of findings (Storage layer). Chat interactions (Retrieval + Interaction layers).
**Goal:** Specify how investigation targets are converted into trustworthy, structured findings — the highest-stakes LLM interaction in the system.

---

## 1. What This Layer Does

The Analysis layer is invoked by the agent loop for each investigation target. For each target, it:

1. Gathers context from episodic memory (events around the target, related templates, stage info).
2. Looks up relevant entries in semantic memory (KB).
3. Builds a focused prompt within working-memory budget.
4. Calls the LLM to produce a hypothesis + suggested actions.
5. Validates the response against the `Finding` schema.
6. Computes confidence from a hybrid of LLM self-assessment and rule-based signals.
7. Optionally accepts a *single* LLM tool-use request for more context, capped to prevent runaway loops.
8. Stores the finding via the Storage layer.

After the loop completes, this layer also renders the accumulated findings into a markdown report.

That's the layer. It does **not** decide what to investigate (that's the agent loop's seeding logic), it does **not** classify templates (that's Enrichment), and it does **not** answer chat questions (that's Retrieval + Interaction).

---

## 2. Design Principles

1. **Context is the product.** The quality of a finding is determined more by what we put in the prompt than by what we ask the LLM. Most of this doc is about context construction.
2. **The LLM is fallible. The frame around it is not.** Schema validation, confidence rules, and KB cross-checks catch the most common LLM errors before they reach the user.
3. **One hypothesis per finding.** Each finding has exactly one cause hypothesis. Multi-hypothesis findings are confusing and harder to act on. If the LLM proposes alternatives, they go into a separate `alternatives` field.
4. **Confidence is computed, not just claimed.** The `confidence` field is derived from a combination of LLM self-rating, KB backing, and evidence strength. The LLM cannot self-assign HIGH confidence without supporting signals.
5. **Limited tool use, no recursion.** The LLM may request one round of additional context per finding ("show me events around line X"). It cannot request more after seeing that context. This bounds latency and prevents infinite loops.
6. **Findings reference evidence, never assert without it.** Every claim in a finding maps to specific event IDs, template IDs, or KB entries. A finding that can't cite evidence is downgraded to LOW confidence or rejected.
7. **The report is generated, not authored.** Markdown is produced by a deterministic renderer from `Finding` records. The LLM never writes free-form report prose.

---

## 3. Inputs and Outputs

### 3.1 Per-target inputs

The Analysis layer receives one investigation target at a time. A target is one of:

```python
@dataclass
class Target:
    kind: FindingKind                  # FATAL_EVENT, ERROR_CASCADE, FIRST_STAGE_WARNING, ...
    primary_event_id: int | None
    primary_template_id: int | None
    stage: str | None
    line_no: int | None
    message_id: str | None
    triggered_by_finding_id: str | None  # set for followups
```

Plus access (via DAOs) to:
- Episodic memory (events, templates, enrichments, stages)
- Semantic memory (KB)
- Working LLM client

### 3.2 Per-target outputs

One `Finding` (defined in Agent doc), persisted to storage, plus optional follow-up targets returned to the agent loop.

### 3.3 Final output

After the agent loop completes, the Analysis layer renders a `report.md` file from all findings, ordered by priority.

---

## 4. Context Construction

The hardest part of this layer. Specified as a deterministic algorithm.

### 4.1 The context budget

For each finding, the total working-memory budget is split:

| Section | Token budget | Why |
|---|---|---|
| System prompt + instructions | 600 | Fixed. |
| Target description | 200 | What we're investigating. |
| KB excerpts | 400 | Most relevant KB entries. |
| Stage summary | 300 | What stage are we in; what else happened in it. |
| Primary template detail | 300 | Template string, count, distribution. |
| Surrounding events | 1800 | The biggest section — actual log lines. |
| Related templates | 500 | Templates that may be related. |
| Output format spec + example | 600 | Strict JSON schema. |
| Output reservation | 800 | LLM response space. |
| **Total** | **5500** | Within `qwen2.5:7b-instruct` budget. |

For smaller models, the surrounding-events budget shrinks first (to ~800 tokens), since it's the easiest section to truncate.

### 4.2 The algorithm

Given a `Target`, build context in this order:

```
1. RESOLVE PRIMARY EVIDENCE
   - If target has primary_event_id: load the event
   - If target has primary_template_id: load the template + its enrichment
   - At least one must exist; otherwise reject the target

2. RESOLVE STAGE
   - If target has stage: use it
   - Else: look up the stage active at primary_event.line_no
   - If no stage detected: stage = "unknown"

3. GATHER KB EXCERPTS
   - If primary_template has message_id: kb.lookup(message_id)
   - Also kb.lookup_by_category(enrichment.semantic_category), top 2
   - Also kb.lookup_by_stage(stage), top 2
   - Deduplicate, cap to 3 entries total, truncate each to ~120 tokens

4. GATHER STAGE SUMMARY
   - Counts of events/templates/severities in this stage
   - First warning in stage (often the smoking gun)
   - Stage start and end lines (or "stage did not complete")

5. GATHER SURROUNDING EVENTS
   - Window: [primary_event.line_no - 50, primary_event.line_no + 20]
   - Filter: keep WARN/ERROR/FATAL, drop INFO/DEBUG unless very few results
   - Deduplicate by template_id within the window (show first occurrence per template only)
   - If still over budget: keep only the 15 closest by line_no
   - Render as: `<line>: <severity> [<msg_id>] <body_truncated_to_150_chars>`

6. GATHER RELATED TEMPLATES
   - Templates with same semantic_category in same stage
   - Templates flagged is_root_cause_indicator in same stage
   - Cap to 5 templates; render as: `T<id>: <severity> <count>× <template_str>`

7. ASSEMBLE PROMPT
   - Stitch sections together in the order shown in §4.1
   - Compute token count
   - If over budget: shrink surrounding-events first, then related-templates, 
     then stage-summary. Never shrink KB excerpts or primary evidence.

8. ATTACH METADATA FOR LATER
   - Capture the event_ids and template_ids that went into the prompt; 
     these become the finding's related_event_ids / related_template_ids.
```

### 4.3 Why this order

Most-important first. Primary evidence and KB excerpts are non-negotiable — without them, the LLM has nothing reliable to work with. Surrounding events are the most informative *and* the most variable in size, so they absorb the budget pressure. Related templates are the easiest to drop entirely if needed.

### 4.4 Special cases

- **No surrounding events.** If the target is at line 1 or the file is very short: skip the surrounding-events section. The LLM gets less context but doesn't see a misleading "context unavailable" string that might confuse it.
- **Missing-completion finding.** Surrounding events become "the last 50 lines of the file," not lines around a focal line. This is the one case where the window shifts.
- **Followup target.** Includes a short reference to the parent finding ("This was queued because finding F-04 suggested investigating X"). Capped at ~80 tokens.

---

## 5. The Investigation Prompt

The prompt has a fixed structure. Words are tunable; structure is not.

### 5.1 Structure

```
[SYSTEM]
You are an EDA log root-cause analyst. Given a target log event, surrounding
context, and reference knowledge, produce ONE focused hypothesis about what
caused this issue and 1-3 specific things the user should check.

CRITICAL RULES:
- Base every claim on the provided evidence. Do not invent details.
- If the evidence is insufficient, say so honestly via confidence="low".
- Do not propose generic advice ("check your code"). Be specific to the evidence.
- Suggest actions the user can take, not actions the agent should take.

[KNOWLEDGE BASE EXCERPTS]
{kb_excerpts}

[STAGE CONTEXT]
Tool: {tool}
Stage: {stage}
Stage stats: {stage_summary}

[PRIMARY EVIDENCE]
Target kind: {target.kind}
Template T{template_id} (count={count}, severity={severity}, category={category}):
  {template_str}
Description (from enrichment): {description}
First seen: line {first_line}; Last seen: line {last_line}

[SURROUNDING EVENTS]
{rendered_events}

[RELATED TEMPLATES]
{related_templates}

[YOUR TASK]
Produce a JSON object with these fields, and nothing else:
  - "title":  short title (≤ 80 chars)
  - "summary": 1-3 sentences in plain English
  - "hypothesis": one cause hypothesis grounded in the evidence above
  - "suggested_actions": list of 1-3 specific things to check or do
  - "kb_references": list of message IDs or runbook IDs you actually used
  - "self_confidence": one of "high", "medium", "low"
  - "alternatives": optional list of {hypothesis, reason} objects, may be empty
  - "evidence_event_lines": list of line numbers from SURROUNDING EVENTS that
    most directly support your hypothesis
  - "needs_more_context": optional object {around_line: int, reason: str} 
    if you need one more retrieval to be confident; omit if not needed

Return ONLY the JSON object. No preamble, no markdown fences.
```

### 5.2 What this prompt does

- Forces the LLM to ground claims in specific lines (`evidence_event_lines`), making hallucinations visible.
- Asks for self-confidence but treats it as input, not output (see §6).
- Allows one round of follow-up retrieval via `needs_more_context`, bounded.
- Restricts the LLM to actions the user can take, not the agent — preventing hallucinated tool calls.
- Permits alternatives but requires the primary hypothesis to be singular.

### 5.3 Prompt versioning

The prompt is versioned (`prompt_version = "v1"` initially). Finding records store the version that produced them. This makes regressions detectable when the prompt is changed.

### 5.4 Temperature

`temperature = 0.2` for analysis. Slightly higher than enrichment (0.1) because some creativity in hypothesis generation is useful, but not so high that the output becomes inconsistent.

---

## 6. Confidence Computation

The LLM's self-rating is one signal among several. The final `confidence` is computed.

### 6.1 The rule

```
def compute_confidence(llm_self, kb_match, evidence_count, msg_id_known,
                        primary_parser_conf_ok):   # None when unavailable
    score = 0
    
    # LLM self-rating
    if llm_self == "high":    score += 2
    elif llm_self == "medium": score += 1
    # low or missing: +0
    
    # KB backing
    if kb_match: score += 2
    
    # Evidence grounding
    if evidence_count >= 3:    score += 2
    elif evidence_count >= 1:  score += 1
    
    # Known message ID
    if msg_id_known: score += 1

    # Parser confidence in the primary evidence (audit C3). Omitted from
    # the score when there is no resolvable primary event to read it from
    # (None) — never a silent 0.
    if primary_parser_conf_ok is True:  score += 1
    
    # Map to enum (thresholds are §11-configurable)
    if score >= 6:     conf = Confidence.HIGH
    elif score >= 4:   conf = Confidence.MEDIUM
    elif score >= 2:   conf = Confidence.LOW
    else:              conf = Confidence.UNKNOWN

    # §6.2 backing cap (audit R4): nothing outside the model's own words
    # agrees → it cannot exceed LOW. Configurable; default on.
    if require_backing_above_low and not (kb_match or msg_id_known):
        conf = min(conf, Confidence.LOW)
    return conf
```

In code these are three orthogonal, single-sourced steps composed in order:
`explain_confidence` (score → enum, with the per-signal breakdown debug mode
shows) → `apply_backing_cap` (§6.2/R4) → `clamp_to_ceiling` (§9.2 follow-up
inheritance). Keeping the cap out of the score keeps the breakdown a faithful
additive sum (`total == sum(parts)`), which the debug trace and tests rely on.

The **C3 parser-confidence signal** is `True` when *all* primary evidence
was parsed above `parser_confidence_min` (a clean tool-specific parse),
`False` for a generic-fallback parse, and `None` when there is no event to
read it from (a §4.4 missing-completion target, or a template with no
resolvable representative event). It makes a weakly-parsed finding score one
band lower than an otherwise-identical cleanly-parsed one — the parser's own
uncertainty is no longer a write-only field.

### 6.2 Why this matters

A small model claiming "high confidence" without KB backing or strong evidence is almost certainly overconfident. The scoring rule resists that; the **backing cap (R4) makes it a hard guarantee**: with neither a KB match nor a known message ID, a finding *cannot* exceed LOW no matter how confidently the model asserts it or how many (real but possibly irrelevant) lines it cites. The cap is configurable (`require_backing_above_low`, default on) so a deployment running with a deliberately sparse or empty KB can opt out rather than see everything pinned LOW.

Conversely, an LLM saying "low confidence" but with strong KB backing and multiple supporting events is probably *more* trustworthy than it claims — the rule lets that bubble up to MEDIUM (the cap never fires when backing exists).

### 6.3 Reporting confidence

The report renders HIGH and MEDIUM findings prominently. LOW findings go in a "Tentative" section. UNKNOWN findings are noted but de-emphasized — they exist so the user can see "the agent looked at this but couldn't say much."

---

## 7. Limited Tool Use (`needs_more_context`)

The LLM may request *one* additional retrieval per finding.

### 7.1 The mechanism

If the LLM's response includes `needs_more_context: {around_line: 50000, reason: "want to see what happened earlier"}`, the Analysis layer:

1. Validates the request: `around_line` must be a valid line number in the file; `reason` must be non-empty.
2. Retrieves a fresh surrounding-events window around that line (using the same algorithm from §4.2 step 5).
3. Issues a second LLM call with the same prompt structure plus a new section `[ADDITIONAL CONTEXT REQUESTED]` containing the new events and the LLM's stated reason.
4. The second response **must not** request more context. If it does, the request is ignored.
5. The finding is built from the second response.

### 7.2 Why limit it to one round

Each LLM call is 2-10 seconds. Allowing unlimited follow-ups would let one finding take an hour. One round gives the LLM a chance to refine when the initial context was off-target, without opening the door to runaway agentic behavior.

### 7.3 Audit logging

Both LLM calls are logged in the audit trail. The follow-up retrieval is itself logged with the requested line and reason. This makes it possible to debug "why did the agent look at line 50000?" later.

### 7.4 Disabling

A config flag `enable_followup_retrieval = false` disables this entirely. Useful for strict latency budgets or for testing without the extra variability.

---

## 8. Output Validation

Every LLM response goes through validation before becoming a `Finding`.

### 8.1 Schema validation

- Must parse as JSON.
- Required fields present: `title`, `summary`, `hypothesis`, `suggested_actions`, `kb_references`, `self_confidence`, `evidence_event_lines`.
- `title` ≤ 80 chars (truncate silently if over).
- `summary` ≤ 500 chars (truncate silently if over).
- `hypothesis` non-empty.
- `suggested_actions` is a list of 1-3 strings, each ≤ 200 chars.
- `self_confidence` is "high", "medium", or "low" (anything else → "low").
- `evidence_event_lines` is a list of integers; each must be a real line in the surrounding-events window.

### 8.2 Cross-reference validation

- `kb_references` must contain only IDs that exist in the KB. Phantom references are stripped (and the stripping is logged).
- `evidence_event_lines` references that don't appear in the actually-provided context are stripped.

### 8.3 Quality gates

A finding is **rejected** (not stored, target marked as failed) if:

- Hypothesis is fewer than 10 characters.
- `suggested_actions` is empty.
- Hypothesis is identical (after normalization) to a finding produced for a different target — likely a generic template response, not specific reasoning.

### 8.4 Failure handling

| Failure | Handling |
|---|---|
| Invalid JSON | One retry with stricter format instructions. Then mark target failed. |
| Schema violation | One retry mentioning the specific violation. Then mark target failed. |
| Quality gate failure | Mark target failed; log to audit. No retry — quality issues don't fix with retry. |
| LLM timeout | Mark target failed; log timeout in audit. |
| LLM service unreachable | Halt the entire Analysis layer gracefully; loop terminates with partial results. |

---

## 9. Follow-up Generation

When a finding is created, the Analysis layer decides whether to generate follow-up targets.

### 9.1 Rules for spawning follow-ups

A finding spawns a follow-up if any of:

1. The hypothesis mentions a specific other message ID present in the log but not yet investigated.
2. The finding is for a `MISSING_COMPLETION` target — automatic follow-up to investigate the last few errors before silence.
3. `kind == ERROR_CASCADE` and the finding identifies a "trigger" event at a different line — follow-up on that line.
4. `confidence == LOW` and KB has no entry for the relevant message ID — follow-up to investigate whether a similar template in a nearby stage might clarify.

### 9.2 Limits

- Maximum 2 follow-ups per finding.
- Follow-ups inherit confidence ceiling: a LOW-confidence parent's follow-ups are capped at MEDIUM.
- Follow-ups are deduplicated against the agent queue before being added (handled by the agent loop, not this layer).

### 9.3 No recursion

A follow-up that produces another finding does *not* spawn its own follow-ups. This bounds the investigation tree depth to 2.

---

## 10. Report Generation

After the agent loop completes, the Analysis layer renders `report.md`.

### 10.1 Renderer, not author

The report is generated by a deterministic Markdown renderer from the `Finding` records. The LLM does not write the report. This guarantees:

- Reproducible output.
- No hallucinated content beyond what's in the findings.
- Easy testing.

### 10.2 Report structure

```markdown
# Log Analysis Report

**File:** {file_path}
**Tool:** {tool} {tool_version}
**Run date:** {analyzed_at}
**Stages detected:** {stage_list}
**Stages completed:** {completed_stages}
**Stages missing completion:** {missing_stages}

## Summary

- {N_high} high-confidence findings
- {N_medium} medium-confidence findings  
- {N_low} tentative findings
- {N_skipped} potential issues not investigated (budget exhausted)

## High Confidence Findings

### {F-001}: {title}
**Stage:** {stage}  
**Severity:** {severity}  
**Evidence:** lines {line_range}

{summary}

**Hypothesis:** {hypothesis}

**Suggested actions:**
1. {action}
2. {action}

**Knowledge base references:** {kb_refs}

---

## Medium Confidence Findings
...

## Tentative Findings
...

## Investigation Notes
- Total templates: {N}
- Templates enriched: {N}
- Templates skipped by triage: {N}
- LLM calls made: {N}
- Wall time: {seconds}s
```

### 10.3 Stable ordering

Findings within each confidence section are ordered by:
1. Severity (FATAL > ERROR > WARN > INFO)
2. Stage order (initial stages first)
3. `finding_id` (insertion order)

This is deterministic. The same set of findings always produces the same report.

### 10.4 Export formats

v1: Markdown only.  
v2: JSON export, HTML export, JIRA-formatted export. Out of scope for this doc.

---

## 11. Configuration

```toml
[analysis]
prompt_version = "v1"
enable_followup_retrieval = true
report_path = "./{logfile}.report.md"

[analysis.llm]
temperature = 0.2
timeout_seconds = 60                    # longer than enrichment; analysis is harder
max_tokens_per_call = 1500              # for the LLM response

[analysis.context]
surrounding_events_window_before = 50
surrounding_events_window_after = 20
max_surrounding_events_kept = 15
max_related_templates = 5
max_kb_excerpts = 3

[analysis.budget]
working_memory_budget_tokens = 5500     # smaller models reduce this in [llm]

[analysis.quality]
min_hypothesis_chars = 10
max_suggested_actions = 3
reject_duplicate_hypotheses = true

[analysis.confidence]
# Score thresholds for the confidence rule in §6.1
high_threshold = 6
medium_threshold = 4
low_threshold = 2
# §6.2 backing cap (audit R4): cap at LOW without kb_match/msg_id_known.
require_backing_above_low = true
# Audit C3: primary parser_confidence above this counts as a clean parse
# (+1). 0.7 separates the tool-specific parsers from the generic fallback.
parser_confidence_min = 0.7

[analysis.followups]
max_per_finding = 2
inherit_confidence_ceiling = true
```

---

## 12. Failure Modes

| Failure | Detection | Handling |
|---|---|---|
| LLM produces ungrounded hypothesis | Quality gate (§8.3) | Reject finding; target marked failed |
| LLM hallucinates KB references | Cross-ref validation | Strip phantom refs; log to audit |
| LLM hallucinates event lines | Cross-ref validation | Strip phantom lines; log to audit |
| LLM claims high confidence without backing | Confidence rule (§6.1) | Downgraded to actual confidence |
| LLM repeats same generic hypothesis | Duplicate detection | Reject |
| Follow-up retrieval requests bad line | Validation in §7.1 | Ignore the request, build finding from first response |
| Two layers stomp on same finding ID | (shouldn't happen, but) | Storage layer enforces uniqueness; this layer retries on collision |
| Stage detection failed for the whole log | Stage = "unknown" everywhere | Findings still produced; report notes stage detection failed |
| KB is empty | All KB-based scoring = 0 | Findings produced with reduced confidence; report notes this |

---

## 13. Performance Targets

- **Per-finding latency:** 5-15 seconds on `qwen2.5:7b-instruct`, including context construction and one LLM call. With follow-up retrieval, double.
- **End-to-end:** 25 findings × 10s avg = ~250 seconds for a typical run. Well within the 10-minute budget from the agent doc.
- **Context construction time:** < 100ms per target (dominated by SQL queries). Negligible vs LLM time.
- **Report rendering:** < 1 second.

---

## 14. Interaction With Other Layers

| Layer | Reads from | Writes to |
|---|---|---|
| Agent loop | — | Sends targets, receives findings, follow-ups |
| Episodic memory (Storage) | events, templates, enrichments, stages | findings, audit_log |
| Semantic memory (KB) | entries by ID, category, stage | — (never writes) |
| LLM client | — | (calls only) |
| Interaction (CLI) | renders reports for display | — |

This layer never writes to semantic memory directly. KB enrichment proposals from chat are handled by the Knowledge Base management commands, not this layer.

---

## 15. Open Questions

1. **Should hypotheses be cached?** Identical (prompt_hash) targets could reuse findings. *Tentative:* yes, but with a shorter TTL than enrichment cache (24h?), because finding quality may improve with prompt iteration.
2. **Should the report include the audit log?** Useful for debugging, noisy for end users. *Tentative:* separate file `report.audit.md`, generated on demand.
3. **How do we handle multi-finding cause chains?** Sometimes A causes B causes C. Currently each is a separate finding. *Tentative:* keep flat; let chat layer surface chains via "what's related to F-04?".
4. **Should `suggested_actions` be machine-parseable?** Each action could be {description, command_to_run}. *Tentative:* no, free text in v1; structured actions are a v2 feature once we know which actions are common.
5. **What about positive findings?** "Routing completed successfully with X% utilization." *Tentative:* out of scope for v1; this layer focuses on issues.

---

## 16. Acceptance Criteria

The Analysis layer is "done" for v1 when:

- [ ] Context construction algorithm in §4.2 implemented and stays within budget on all benchmark logs.
- [ ] Prompt from §5 finalized at v1 and produces parseable output on a held-out test set.
- [ ] Confidence computation rule from §6.1 implemented; cannot produce HIGH without KB or evidence backing.
- [ ] Limited tool-use mechanism from §7 works and is bounded to one round.
- [ ] All validation steps in §8 implemented with passing tests for each failure mode.
- [ ] Follow-up generation respects the rules in §9 including the inheritance ceiling.
- [ ] Report renderer produces deterministic output; same findings → same bytes.
- [ ] All 9 failure modes in §12 have passing tests.
- [ ] Per-finding latency meets §13 targets on benchmark hardware.
- [ ] End-to-end run on a real Innovus log produces a coherent report a domain user finds useful (qualitative — requires a human review pass).
