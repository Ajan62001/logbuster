"""Debug trace — observability for the highest-stakes LLM interaction.

The ``audit`` list (shared with clustering/enrichment) records *summaries*
("ok F-004 conf=medium"). When a finding looks wrong the question is always
"what did the model actually see and say?" — and nothing else captures the
full prompt or the raw completion. This module is that capture: a structured
per-target ``DebugRecord`` and a deterministic Markdown renderer.

It is pure data + formatting. The layer fills it only when
``AnalysisConfig.debug`` is set; every capture site there is guarded, so a
non-debug run pays nothing. This realises the §15 open-question-2 idea ("a
separate report.audit.md, generated on demand") concretely.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class LLMCall:
    """One raw round-trip (the first call, a §8.4 reformat retry, the §7
    second call — each is a distinct entry, in order)."""

    n: int
    label: str                     # "primary" | "reformat-retry" | "followup"
    system: str
    user: str
    raw: str                       # the model's verbatim completion


@dataclass
class DebugRecord:
    """Everything that happened for one ``Target``."""

    target: str                                # repr of the Target
    rejected: str | None = None                # set if §4.2 step 1 failed

    # Context (§4) — what we decided to show the model and why.
    stage: str = ""
    severity: str = ""
    line_range: tuple[int, int] | None = None
    kb_match: bool = False
    msg_id_known: bool = False
    kb_empty: bool = False
    provided_lines: list[int] = field(default_factory=list)
    related_event_ids: list[int] = field(default_factory=list)
    related_template_ids: list[int] = field(default_factory=list)
    prompt_tokens_est: int = 0

    llm_calls: list[LLMCall] = field(default_factory=list)

    # Validation (§8).
    validation_outcome: str = ""
    validation_reason: str = ""
    strip_notes: list[str] = field(default_factory=list)

    # Confidence (§6) — the arithmetic, not just the verdict.
    confidence_inputs: dict = field(default_factory=dict)
    confidence_breakdown: dict = field(default_factory=dict)
    confidence_final: str = ""
    confidence_ceiling: str | None = None      # §9.2, if a parent clamped it
    confidence_backing_cap: bool = False       # §6.2/R4, capped to LOW

    # Outcome.
    status: str = ""
    finding_id: str | None = None
    result_reason: str = ""
    followups: list[str] = field(default_factory=list)   # repr of Targets


class DebugTrace:
    """Append-only, one ``DebugRecord`` per analysed target, in order."""

    def __init__(self) -> None:
        self.records: list[DebugRecord] = []

    def new(self, target_repr: str) -> DebugRecord:
        r = DebugRecord(target=target_repr)
        self.records.append(r)
        return r

    def __len__(self) -> int:
        return len(self.records)


def _fence(text: str) -> str:
    # Keep prompts/responses verbatim; never let a ``` inside collapse it.
    safe = text.replace("```", "`​``")
    return f"```\n{safe}\n```"


def render_debug(trace: DebugTrace) -> str:
    """Deterministic Markdown for a whole run (same trace → same bytes)."""
    L: list[str] = ["# Analysis Debug Trace", "",
                    f"{len(trace)} target(s) analysed.", ""]
    for i, r in enumerate(trace.records, 1):
        L += [f"## {i}. {r.finding_id or '(no finding)'} — {r.status or '?'}",
              "", f"**Target:** `{r.target}`", ""]
        if r.rejected:
            L += [f"**Rejected before LLM (§4.2 step 1):** {r.rejected}",
                  "", "---", ""]
            continue

        L += ["**Context (§4):**",
              f"- stage=`{r.stage}` severity=`{r.severity}` "
              f"line_range=`{r.line_range}`",
              f"- kb_match=`{r.kb_match}` msg_id_known=`{r.msg_id_known}` "
              f"kb_empty=`{r.kb_empty}`",
              f"- prompt ≈ {r.prompt_tokens_est} tokens; "
              f"provided_lines={r.provided_lines}",
              f"- related_event_ids={r.related_event_ids}",
              f"- related_template_ids={r.related_template_ids}",
              ""]

        for c in r.llm_calls:
            L += [f"### LLM call {c.n} ({c.label})", "",
                  "**System prompt:**", _fence(c.system), "",
                  "**User prompt:**", _fence(c.user), "",
                  "**Raw response:**", _fence(c.raw), ""]

        L += ["**Validation (§8):** "
              f"`{r.validation_outcome}`"
              + (f" — {r.validation_reason}" if r.validation_reason else "")]
        for n in r.strip_notes:
            L.append(f"- {n}")
        L.append("")

        if r.confidence_inputs:
            ci, cb = r.confidence_inputs, r.confidence_breakdown
            L += ["**Confidence (§6):**",
                  f"- inputs: self=`{ci.get('self')}` "
                  f"kb_match=`{ci.get('kb_match')}` "
                  f"evidence={ci.get('evidence_count')} "
                  f"msg_id_known=`{ci.get('msg_id_known')}` "
                  f"primary_parser_conf=`{ci.get('primary_parser_conf')}`",
                  f"- score: " + " + ".join(
                      f"{k}={v}" for k, v in cb.items() if k != "total")
                  + f"  →  total={cb.get('total')}",
                  f"- final=`{r.confidence_final}`"
                  + (" (capped to LOW: no KB/msg-id backing, §6.2/R4)"
                     if r.confidence_backing_cap else "")
                  + (f" (clamped by parent ceiling `{r.confidence_ceiling}`,"
                     f" §9.2)" if r.confidence_ceiling else ""),
                  ""]

        L += [f"**Outcome:** `{r.status}`"
              + (f" {r.finding_id}" if r.finding_id else "")
              + (f" — {r.result_reason}" if r.result_reason else "")]
        if r.followups:
            L.append("**Follow-ups spawned (§9):**")
            for f in r.followups:
                L.append(f"- `{f}`")
        L += ["", "---", ""]
    return "\n".join(L)
