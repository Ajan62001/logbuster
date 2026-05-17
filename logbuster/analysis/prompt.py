"""The investigation prompt — §5 of analysis_design.md.

"Words are tunable; structure is not." (§5.1) The section *order* and the
output contract are fixed; the prose is what ``PROMPT_VERSION`` guards. Every
finding records the version that produced it (§5.3) so a prompt change makes
regressions detectable — the same discipline the enrichment prompt uses.

This module owns the *text and assembly* only. The *budget* (which sections
shrink when over 5500 tokens, §4.1/§4.2 step 7) is ``context.py``'s job, so
this stays a pure string builder with no policy.
"""

from __future__ import annotations

# §5.3: bump on any change to the SYSTEM block or the [YOUR TASK] contract.
PROMPT_VERSION = "v1"

# §8.4: prepended verbatim on the single reformat retry after invalid JSON.
STRICT_PREFIX = (
    "Your previous response was not valid JSON. Respond with ONE valid JSON "
    "object ONLY — no preamble, no explanation, no markdown fences.\n\n"
)

# §5.1 [SYSTEM]. Goes as the system message (cf. enrichment's split).
SYSTEM_PROMPT = """\
You are an EDA log root-cause analyst. Given a target log event, surrounding
context, and reference knowledge, produce ONE focused hypothesis about what
caused this issue and 1-3 specific things the user should check.

CRITICAL RULES:
- Base every claim on the provided evidence. Do not invent details.
- If the evidence is insufficient, say so honestly via self_confidence="low".
- Do not propose generic advice ("check your code"). Be specific to the
  evidence.
- Suggest actions the user can take, not actions the agent should take."""

# §5.1 [YOUR TASK]. The strict output contract — its own §4.1 budget line.
TASK_SPEC = """\
[YOUR TASK]
Produce a JSON object with these fields, and nothing else:
  - "title": short title (<= 80 chars)
  - "summary": 1-3 sentences in plain English
  - "hypothesis": one cause hypothesis grounded in the evidence above
  - "suggested_actions": list of 1-3 specific things to check or do
  - "kb_references": list of message IDs or runbook IDs you actually used
  - "self_confidence": one of "high", "medium", "low"
  - "alternatives": optional list of {"hypothesis": ..., "reason": ...}
    objects, may be empty
  - "evidence_event_lines": list of line numbers from SURROUNDING EVENTS
    that most directly support your hypothesis
  - "needs_more_context": optional object {"around_line": int,
    "reason": str} if you need one more retrieval to be confident; omit if
    not needed

Return ONLY the JSON object. No preamble, no markdown fences."""

# Section headers — fixed (§5.1). The order here *is* the contract; the
# §4.1 budget table is keyed by these same section names.
H_FOLLOWUP    = "[FOLLOWUP CONTEXT]"
H_KB          = "[KNOWLEDGE BASE EXCERPTS]"
H_STAGE       = "[STAGE CONTEXT]"
H_PRIMARY     = "[PRIMARY EVIDENCE]"
H_SURROUNDING = "[SURROUNDING EVENTS]"
H_RELATED     = "[RELATED TEMPLATES]"
H_ADDITIONAL  = "[ADDITIONAL CONTEXT REQUESTED]"   # §7.1 second call only


def build_system_prompt() -> str:
    """Stable for a given ``PROMPT_VERSION`` (§5.3)."""
    return SYSTEM_PROMPT


def _section(header: str, body: str | None) -> str | None:
    if not body:
        return None
    return f"{header}\n{body.rstrip()}"


def assemble_user_prompt(*, kb: str, stage: str, primary: str,
                         surrounding: str | None, related: str,
                         followup: str | None = None,
                         additional: str | None = None) -> str:
    """Stitch the §5.1 sections in fixed order, then the §5.1 task spec.

    ``followup`` (§4.4) precedes the evidence so the model reads "why am I
    here" first. ``additional`` (§7.1) is appended only on the bounded
    second call. A falsy section is dropped entirely rather than rendered as
    a misleading "unavailable" placeholder (§4.4 "No surrounding events").
    """
    parts = [
        _section(H_FOLLOWUP, followup),
        _section(H_KB, kb),
        _section(H_STAGE, stage),
        _section(H_PRIMARY, primary),
        _section(H_SURROUNDING, surrounding),
        _section(H_RELATED, related),
        _section(H_ADDITIONAL, additional),
    ]
    body = "\n\n".join(p for p in parts if p)
    return f"{body}\n\n{TASK_SPEC}"
