"""Report generation — §10 of analysis_design.md.

"The report is generated, not authored." (design principle 7) A deterministic
Markdown renderer over ``Finding`` records: the LLM never writes a byte of
it. §10.3 fixes the ordering, so the same findings always produce the same
bytes (acceptance §16) — that is what makes the renderer testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .memory import FileMeta
from .schema import Confidence, Finding

# §10.3 ordering key part 1.
_SEV_RANK = {"FATAL": 0, "ERROR": 1, "WARN": 2, "NOTE": 3,
             "INFO": 4, "DEBUG": 5, "UNKNOWN": 6}


@dataclass
class ReportStats:
    """§10.2 "Investigation Notes" inputs — supplied by the agent loop /
    upstream layers, not invented by the renderer."""

    total_templates: int = 0
    templates_enriched: int = 0
    templates_skipped_by_triage: int = 0
    llm_calls: int = 0
    wall_seconds: float = 0.0
    skipped_targets: int = 0          # §10.2 "not investigated (budget)"
    notes: list[str] = field(default_factory=list)   # §12 caveats


def _order_key(f: Finding, stage_order: dict[str, int]) -> tuple:
    # §10.3: severity, then stage order (initial stages first), then
    # finding_id (insertion order — ids are zero-padded so lexical == order).
    return (_SEV_RANK.get(f.severity, 99),
            stage_order.get(f.stage, len(stage_order)),
            f.finding_id)


def _fmt_finding(f: Finding) -> str:
    lr = (f"lines {f.line_range[0]}-{f.line_range[1]}"
          if f.line_range else "n/a")
    out = [f"### {f.finding_id}: {f.title or '(untitled)'}",
           f"**Stage:** {f.stage}  ",
           f"**Severity:** {f.severity}  ",
           f"**Evidence:** {lr}",
           "",
           f.summary or "(no summary)",
           "",
           f"**Hypothesis:** {f.hypothesis}",
           ""]
    out.append("**Suggested actions:**")
    for i, a in enumerate(f.suggested_actions, 1):
        out.append(f"{i}. {a}")
    out.append("")
    if f.alternatives:
        out.append("**Alternatives considered:**")
        for alt in f.alternatives:
            out.append(f"- {alt.hypothesis} — {alt.reason}")
        out.append("")
    refs = ", ".join(f.kb_references) if f.kb_references else "none"
    out.append(f"**Knowledge base references:** {refs}")
    if f.triggered_by_finding_id:
        out.append(f"*(follow-up of {f.triggered_by_finding_id})*")
    out.append("")
    out.append("---")
    return "\n".join(out)


def _section(title: str, findings: list[Finding],
             stage_order: dict[str, int]) -> list[str]:
    if not findings:
        return []
    body = [f"## {title}", ""]
    for f in sorted(findings, key=lambda x: _order_key(x, stage_order)):
        body.append(_fmt_finding(f))
        body.append("")
    return body


def render_report(findings: list[Finding], meta: FileMeta,
                  stats: ReportStats | None = None) -> str:
    """Render `report.md` (§10.2). Deterministic for a given input."""
    stats = stats or ReportStats()
    stage_order = {s: i for i, s in enumerate(meta.stages_detected)}

    buckets: dict[Confidence, list[Finding]] = {
        Confidence.HIGH: [], Confidence.MEDIUM: [],
        Confidence.LOW: [], Confidence.UNKNOWN: []}
    for f in findings:
        buckets[f.confidence].append(f)

    when = (meta.analyzed_at.isoformat(timespec="seconds")
            if meta.analyzed_at else "unknown")
    ver = f" {meta.tool_version}" if meta.tool_version else ""
    L: list[str] = [
        "# Log Analysis Report",
        "",
        f"**File:** {meta.file_path}",
        f"**Tool:** {meta.tool or 'unknown'}{ver}",
        f"**Run date:** {when}",
        f"**Stages detected:** "
        f"{', '.join(meta.stages_detected) or 'none'}",
        f"**Stages completed:** "
        f"{', '.join(meta.stages_completed) or 'none/unknown'}",
        f"**Stages missing completion:** "
        f"{', '.join(meta.stages_missing_completion) or 'none/unknown'}",
        "",
        "## Summary",
        "",
        f"- {len(buckets[Confidence.HIGH])} high-confidence findings",
        f"- {len(buckets[Confidence.MEDIUM])} medium-confidence findings",
        f"- {len(buckets[Confidence.LOW])} tentative findings",
        f"- {stats.skipped_targets} potential issues not investigated "
        f"(budget exhausted)",
    ]
    if buckets[Confidence.UNKNOWN]:
        L.append(f"- {len(buckets[Confidence.UNKNOWN])} inconclusive "
                 f"(looked, but too little to say)")
    L.append("")

    # §6.3: HIGH/MEDIUM prominent, LOW → "Tentative", UNKNOWN de-emphasized.
    L += _section("High Confidence Findings",
                  buckets[Confidence.HIGH], stage_order)
    L += _section("Medium Confidence Findings",
                  buckets[Confidence.MEDIUM], stage_order)
    L += _section("Tentative Findings",
                  buckets[Confidence.LOW], stage_order)

    if buckets[Confidence.UNKNOWN]:
        L += ["## Inconclusive", ""]
        for f in sorted(buckets[Confidence.UNKNOWN],
                        key=lambda x: _order_key(x, stage_order)):
            L.append(f"- {f.finding_id} ({f.stage}/{f.severity}): "
                     f"{f.title or f.hypothesis[:80]}")
        L.append("")

    L += ["## Investigation Notes",
          "",
          f"- Total templates: {stats.total_templates}",
          f"- Templates enriched: {stats.templates_enriched}",
          f"- Templates skipped by triage: "
          f"{stats.templates_skipped_by_triage}",
          f"- LLM calls made: {stats.llm_calls}",
          f"- Wall time: {stats.wall_seconds:.1f}s"]
    for n in stats.notes:                       # §12 caveats (KB empty, …)
        L.append(f"- Note: {n}")
    L.append("")
    return "\n".join(L)
