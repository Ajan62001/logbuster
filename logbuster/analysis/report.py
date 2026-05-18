"""Report generation — §10 of analysis_design.md.

"The report is generated, not authored." (design principle 7) A deterministic
Markdown renderer over ``Finding`` records: the LLM never writes a byte of
it. §10.3 fixes the ordering, so the same findings always produce the same
bytes (acceptance §16) — that is what makes the renderer testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .causality import SEV_RANK as _SEV_RANK
from .causality import build_causal_graph
from .causality import chain_summary as _chain_summary
from .causality import order_key as _order_key
from .memory import FileMeta
from .schema import Confidence, Finding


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


@dataclass(frozen=True)
class _RootAnnot:
    """The §15.3 per-finding root-cause annotations the renderer threads
    through each finding block — one value instead of two parallel dicts."""
    backref: dict            # finding_id -> its root finding_id
    weak_root: dict          # root finding_id -> is-weak-temporal-only


def _fmt_finding(f: Finding, annot: _RootAnnot | None = None) -> str:
    lr = (f"lines {f.line_range[0]}-{f.line_range[1]}"
          if f.line_range else "n/a")
    out = [f"### {f.finding_id}: {f.title or '(untitled)'}",
           f"**Stage:** {f.stage}  ",
           f"**Severity:** {f.severity}  ",
           f"**Evidence:** {lr}"]
    rid = annot.backref.get(f.finding_id) if annot else None
    if rid:
        if annot.weak_root.get(rid):
            out.append(f"*(likely related to {rid} — "
                       f"see Root Cause Summary)*")
        else:
            out.append(f"*(downstream of {rid} — "
                       f"see Root Cause Summary)*")
    out += ["",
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
             stage_order: dict[str, int],
             annot: _RootAnnot | None = None) -> list[str]:
    if not findings:
        return []
    body = [f"## {title}", ""]
    for f in sorted(findings, key=lambda x: _order_key(x, stage_order)):
        body.append(_fmt_finding(f, annot))
        body.append("")
    return body


def _root_cause_section(graph, by_id: dict) -> list[str]:
    """§15.3: deterministic Root Cause Summary, rendered from the causal
    graph (never the LLM). Always present so the report stays byte-stable."""
    L = ["## Root Cause Summary", ""]
    if not graph.chains:
        L += ["- No causal chains detected; findings appear independent.",
              "", "---", ""]
        return L
    independent = [n for n in graph.nodes if n.role == "independent"]
    in_chains, n_chains, n_indep = _chain_summary(graph)
    cw = "chain" if n_chains == 1 else "chains"
    head = f"{in_chains} findings organized into {n_chains} causal {cw}"
    if independent:
        iw = "finding stands" if n_indep == 1 else "findings stand"
        head += f"; {n_indep} {iw} alone"
    L += [head + ".", ""]

    root_members = {n.finding_id: set(n.member_finding_ids)
                    for n in graph.nodes}
    for c in graph.chains:
        root = by_id[c.root_finding_id]
        title = (f"Likely root cause (weak temporal link): "
                 if c.weak else "Probable root cause: ")
        L += [f"### {title}{root.finding_id} — "
              f"{root.title or '(untitled)'}",
              "",
              f"**Confidence:** {root.confidence.value.upper()}  ",
              f"**Stage:** {root.stage}  ",
              f"**Chain:** {' → '.join(c.ordered_finding_ids)}"
              + ("  (weak temporal link)" if c.weak else "")]
        # Exclude *every* member the root node absorbed (near-dupes), not
        # just the root id, so the listed ids match symptom_count exactly.
        rm = root_members.get(c.root_finding_id, {c.root_finding_id})
        syms = [m for m in c.member_finding_ids if m not in rm]
        tail = f" ({', '.join(syms)})" if syms else ""
        L += [f"**Downstream symptoms:** {c.symptom_count}{tail}", ""]
        verb = ("are temporally related to (proximity only)"
                if c.weak else "are downstream of")
        L += [f"{root.finding_id} is the earliest finding in this chain; "
              f"the remaining finding(s) {verb} it.", ""]

    if independent:
        L += ["### Independent findings", ""]
        for node in independent:
            f = by_id[node.finding_id]
            L.append(f"- {f.finding_id} ({f.stage}/{f.severity}): "
                     f"{f.title or f.hypothesis[:80]} — no causal link "
                     f"established.")
        L.append("")
    L += ["---", ""]
    return L


def render_report(findings: list[Finding], meta: FileMeta,
                  stats: ReportStats | None = None) -> str:
    """Render `report.md` (§10.2). Deterministic for a given input."""
    stats = stats or ReportStats()
    stage_order = {s: i for i, s in enumerate(meta.stages_detected)}
    graph = build_causal_graph(findings, stage_order)
    by_id = {f.finding_id: f for f in findings}
    annot = _RootAnnot(graph.backref,
                       {c.root_finding_id: c.weak for c in graph.chains})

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
    if graph.chains:
        n_in, n_chains, n_indep = _chain_summary(graph)
        L.append(f"- {n_in} findings organized into {n_chains} "
                 f"causal chain(s) ({n_indep} independent)")
    if buckets[Confidence.UNKNOWN]:
        L.append(f"- {len(buckets[Confidence.UNKNOWN])} inconclusive "
                 f"(looked, but too little to say)")
    L.append("")
    L += _root_cause_section(graph, by_id)

    # §6.3: HIGH/MEDIUM prominent, LOW → "Tentative", UNKNOWN de-emphasized.
    L += _section("High Confidence Findings",
                  buckets[Confidence.HIGH], stage_order, annot)
    L += _section("Medium Confidence Findings",
                  buckets[Confidence.MEDIUM], stage_order, annot)
    L += _section("Tentative Findings",
                  buckets[Confidence.LOW], stage_order, annot)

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
