"""Context construction — §4 of analysis_design.md.

"Context is the product." (design principle 1) This is the deterministic
algorithm from §4.2, most-important-section-first, with the §4.1 budget and
the §4.2-step-7 shrink order (surrounding → related → stage; never KB or
primary). Everything here is pure and side-effect-free given the DAOs, so a
benchmark log always builds the same prompt (acceptance §16).

The token estimate is a stdlib heuristic (~4 chars/token, the usual
English-ish ratio). The budget only needs a stable, monotone proxy to decide
*what to drop*; it is never reported to the user, so an exact tokenizer
(a new dependency) would buy nothing — the same "no new dep" stance the rest
of the codebase takes.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..enrichment.schema import Enrichment, EnrichmentStatus
from ..schema import Event, Severity
from .config import AnalysisConfig
from .memory import (UNKNOWN_STAGE, EpisodicMemory, KnowledgeBase,
                     StageSummary)
from .prompt import assemble_user_prompt, build_system_prompt
from .schema import FindingKind, Target

# §4.2 step 5: severities that survive the noise filter unconditionally.
_SIGNAL = {Severity.WARN, Severity.ERROR, Severity.FATAL}
# "unless very few results" — below this many signal events, keep INFO/DEBUG
# too so a quiet window still gives the model something to read.
_FEW_RESULTS = 3


def estimate_tokens(text: str) -> int:
    """Monotone ~chars/4 proxy. Deterministic; only used for budget cuts."""
    return (len(text) + 3) // 4


@dataclass
class BuiltContext:
    """Everything the layer needs for one LLM call plus the §4.2-step-8
    metadata that becomes the finding's evidence references."""

    system: str
    user: str

    # §4.2 step 8 — captured ids that went into the prompt.
    related_event_ids: list[int] = field(default_factory=list)
    related_template_ids: list[int] = field(default_factory=list)
    # Lines actually rendered in SURROUNDING — §8.2 strips any
    # ``evidence_event_lines`` not in here.
    provided_lines: set[int] = field(default_factory=set)
    # KB ref ids actually shown — §8.2 strips phantom ``kb_references``.
    kb_ref_ids: set[str] = field(default_factory=set)

    # §6 confidence signals.
    kb_match: bool = False
    msg_id_known: bool = False
    # Audit C3: parser_confidence of the resolved primary evidence (the
    # primary event, or a representative event of the primary template).
    # None when there is no event to read it from (§4.4 missing-completion,
    # or a template with no resolvable representative event).
    primary_parser_conf: float | None = None
    kb_empty: bool = False                 # §12 report note

    # Placement → finding fields.
    stage: str = UNKNOWN_STAGE
    severity: str = "UNKNOWN"
    line_range: tuple[int, int] | None = None
    primary_template_id: int | None = None
    primary_line: int | None = None
    total_lines: int = 0

    # Set instead of the above when §4.2 step 1 fails.
    rejected: str | None = None

    # Kept so the §7 second call can re-stitch without recomputing
    # the expensive sections.
    _sections: dict = field(default_factory=dict, repr=False)


# --- §4.2 step renderers --------------------------------------------------

def _truncate_tokens(text: str, max_tokens: int) -> str:
    if estimate_tokens(text) <= max_tokens:
        return text
    cut = max_tokens * 4
    return text[:cut].rstrip() + "…"


def _render_kb(target: Target, primary_template, enr: Enrichment | None,
               stage: str, kb: KnowledgeBase,
               cfg: AnalysisConfig) -> tuple[str, set[str], bool, bool, str | None]:
    """§4.2 step 3. Returns (block, ref_ids, kb_match, msg_id_known, msg_id)."""
    msg_id = target.message_id
    if msg_id is None and primary_template is not None:
        md = primary_template.message_id_distribution
        if md:
            msg_id = max(md, key=md.get)

    seen: dict[str, object] = {}
    if msg_id:
        e = kb.lookup(msg_id)
        if e is not None:
            seen[e.ref_id] = e
    cat = (enr.semantic_category.value
           if enr is not None and enr.status in (EnrichmentStatus.OK,
                                                 EnrichmentStatus.CACHED)
           and enr.semantic_category is not None else None)
    if cat:
        for e in kb.lookup_by_category(cat, 2):
            seen.setdefault(e.ref_id, e)
    for e in kb.lookup_by_stage(stage, 2):
        seen.setdefault(e.ref_id, e)

    entries = list(seen.values())[:cfg.context.max_kb_excerpts]
    lines = []
    for e in entries:
        body = _truncate_tokens(e.text, cfg.context.kb_excerpt_tokens)
        lines.append(f"- [{e.ref_id}] {body}")
    msg_known = bool(msg_id) and (
        kb.lookup(msg_id) is not None or msg_id in kb.known_message_ids())
    block = "\n".join(lines) if lines else "(no relevant KB entries found)"
    return block, {e.ref_id for e in entries}, bool(entries), msg_known, msg_id


def _render_stage(tool: str, stage: str, s: StageSummary) -> str:
    sev = ", ".join(f"{k}={v}" for k, v in sorted(s.severity_counts.items()))
    if s.completed is True:
        span = f"lines {s.start_line}-{s.end_line} (completed)"
    elif s.completed is False:
        span = f"lines {s.start_line}-{s.end_line} (stage did not complete)"
    elif s.start_line is not None:
        span = f"lines {s.start_line}-{s.end_line}"
    else:
        span = "no events recorded for this stage"
    fw = ""
    if s.first_warning is not None:
        w = s.first_warning
        fw = (f"\nFirst warning: line {w.line_no} {w.severity.value} "
              f"{w.body[:120]}")
    return (f"Tool: {tool}\nStage: {stage}\n"
            f"Stage stats: {s.event_count} events, {s.template_count} "
            f"templates, {sev or 'none'}; {span}{fw}")


def _render_primary(target: Target, primary_template, enr: Enrichment | None,
                    primary_event: Event | None) -> tuple[str, str]:
    """Returns (block, severity_str)."""
    if primary_template is not None:
        t = primary_template
        sd = t.severity_distribution
        sev = max(sd, key=sd.get) if sd else "UNKNOWN"
        cat = (enr.semantic_category.value
               if enr is not None and enr.semantic_category is not None
               else "unclassified")
        desc = (enr.description if enr is not None and enr.description
                else "(no enrichment description)")
        block = (
            f"Target kind: {target.kind.value}\n"
            f"Template T{t.template_id} (count={t.event_count}, "
            f"severity={sev}, category={cat}):\n  {t.template_str}\n"
            f"Description (from enrichment): {desc}\n"
            f"First seen: line {t.first_line}; Last seen: line {t.last_line}")
        return block, sev
    if primary_event is not None:
        # Event-only target (no clustered template).
        ev = primary_event
        sev = ev.severity.value
        mid = f" [{ev.message_id}]" if ev.message_id else ""
        block = (f"Target kind: {target.kind.value}\n"
                 f"Primary event: line {ev.line_no} {sev}{mid} {ev.body}")
        return block, sev
    # §4.4 missing-completion with no event/template: the evidence is the
    # absence itself; the tail is shown in SURROUNDING / STAGE CONTEXT.
    block = (f"Target kind: {target.kind.value}\n"
             f"No completion marker was found. Investigate why the run "
             f"stopped — the stage summary and the last events of the file "
             f"are below.")
    return block, "UNKNOWN"


def _render_event(ev: Event, width: int) -> str:
    mid = f" [{ev.message_id}]" if ev.message_id else ""
    body = ev.body.replace("\n", " ")[:width]
    return f"{ev.line_no}: {ev.severity.value}{mid} {body}"


def _gather_surrounding(target: Target, mem: EpisodicMemory,
                        focal: int | None, cfg: AnalysisConfig,
                        keep_cap: int | None = None
                        ) -> tuple[str | None, list[Event]]:
    """§4.2 step 5 + §4.4 special cases. Returns (block_or_None, events)."""
    c = cfg.context
    cap = c.max_surrounding_events_kept if keep_cap is None else keep_cap

    if target.kind is FindingKind.MISSING_COMPLETION:
        # §4.4: the window becomes "the last N lines of the file".
        win = mem.last_events(c.surrounding_events_window_before)
    elif focal is None or focal <= 1:
        # §4.4: line 1 / no focal → omit the section (no misleading
        # "unavailable" placeholder).
        return None, []
    else:
        win = mem.events_in_window(focal - c.surrounding_events_window_before,
                                   focal + c.surrounding_events_window_after)
    if not win:
        return None, []

    signal = [e for e in win if e.severity in _SIGNAL]
    pool = win if len(signal) < _FEW_RESULTS else signal

    # Dedupe by template_id — first occurrence per template only. Events
    # with no template_id are structurally distinct, keep each.
    seen_tpl: set[int] = set()
    deduped: list[Event] = []
    for e in pool:
        if e.template_id is not None:
            if e.template_id in seen_tpl:
                continue
            seen_tpl.add(e.template_id)
        deduped.append(e)

    if len(deduped) > cap:
        anchor = focal if focal is not None else deduped[-1].line_no
        deduped = sorted(
            deduped, key=lambda e: abs(e.line_no - anchor))[:cap]
        deduped.sort(key=lambda e: e.line_no)

    block = "\n".join(_render_event(e, c.event_body_chars) for e in deduped)
    return block, deduped


def _render_related(stage: str, primary_tid: int | None,
                    enr: Enrichment | None, mem: EpisodicMemory,
                    cfg: AnalysisConfig) -> tuple[str, list[int]]:
    """§4.2 step 6. Same semantic_category in stage, plus root-cause-
    indicator templates in stage. Excludes the primary template."""
    want_cat = (enr.semantic_category.value
                if enr is not None and enr.semantic_category is not None
                else None)
    out: list = []
    for t in mem.templates_in_stage(stage):
        if t.template_id == primary_tid:
            continue
        te = mem.get_enrichment(t.template_id)
        cat = (te.semantic_category.value
               if te is not None and te.semantic_category is not None
               else None)
        rci = bool(te.is_root_cause_indicator) if te is not None else False
        if (want_cat is not None and cat == want_cat) or rci:
            out.append(t)
        if len(out) >= cfg.context.max_related_templates:
            break
    if not out:
        return "(no related templates in this stage)", []
    lines = []
    for t in out:
        sd = t.severity_distribution
        sev = max(sd, key=sd.get) if sd else "UNKNOWN"
        lines.append(f"T{t.template_id}: {sev} {t.event_count}× "
                     f"{(t.template_str or '')[:120]}")
    return "\n".join(lines), [t.template_id for t in out]


def _render_followup(target: Target, cfg: AnalysisConfig) -> str | None:
    """§4.4 followup target — a short capped parent reference."""
    if not target.triggered_by_finding_id:
        return None
    txt = (f"This was queued because finding "
           f"{target.triggered_by_finding_id} suggested investigating this "
           f"({target.kind.value}"
           + (f", line {target.line_no}" if target.line_no else "") + ").")
    return _truncate_tokens(txt, cfg.context.followup_parent_ref_tokens)


# --- the §4.2 driver ------------------------------------------------------

def build_context(target: Target, mem: EpisodicMemory, kb: KnowledgeBase,
                   cfg: AnalysisConfig) -> BuiltContext:
    """Run §4.2 steps 1-8. On a step-1 failure returns a context whose
    ``rejected`` is set (the layer marks the target failed, §4.2 step 1)."""
    c = cfg.context

    # STEP 1 — RESOLVE PRIMARY EVIDENCE.
    primary_event = (mem.get_event(target.primary_event_id)
                     if target.primary_event_id is not None else None)
    primary_tid = target.primary_template_id
    if primary_tid is None and primary_event is not None:
        primary_tid = primary_event.template_id
    primary_template = (mem.get_template(primary_tid)
                        if primary_tid is not None else None)
    # §4.2 step 1 requires primary evidence — except for the §4.4
    # missing-completion case, whose evidence *is* the absent completion
    # plus the file tail, so it is legitimately allowed to carry neither.
    is_missing = target.kind is FindingKind.MISSING_COMPLETION
    if primary_event is None and primary_template is None and not is_missing:
        return BuiltContext(system="", user="",
                            rejected="no primary evidence (§4.2 step 1)")
    enr = mem.get_enrichment(primary_tid) if primary_tid is not None else None

    # Audit C3: parser_confidence of the primary evidence. A primary event
    # carries it directly; a template-only target reads a representative
    # event (the template's first line — event ids are 1-indexed line_nos,
    # and a Drain3 cluster is parser-homogeneous so one event is faithful).
    if primary_event is not None:
        primary_parser_conf = primary_event.parser_confidence
    elif primary_template is not None:
        rep = mem.get_event(primary_template.first_line)
        primary_parser_conf = rep.parser_confidence if rep is not None else None
    else:
        primary_parser_conf = None

    # STEP 2 — RESOLVE STAGE.
    focal = (target.line_no
             or (primary_event.line_no if primary_event else None)
             or (primary_template.first_line if primary_template else None))
    stage = target.stage
    if not stage and focal is not None:
        stage = mem.stage_at_line(focal)
    if not stage and is_missing:                  # §4.4: derive from the tail
        tail = mem.last_events(1)
        stage = tail[0].stage if tail else None
    stage = stage or UNKNOWN_STAGE

    # STEP 3 — KB EXCERPTS (never shrunk).
    kb_block, kb_ids, kb_match, msg_known, _ = _render_kb(
        target, primary_template, enr, stage, kb, cfg)

    # STEP 4 — STAGE SUMMARY.
    stage_block = _render_stage(mem.file_meta().tool, stage,
                                mem.stage_summary(stage))

    # STEP 5 — SURROUNDING EVENTS.
    surrounding_block, surrounding_evs = _gather_surrounding(
        target, mem, focal, cfg)

    # STEP 6 — RELATED TEMPLATES.
    related_block, related_ids = _render_related(
        stage, primary_tid, enr, mem, cfg)

    # PRIMARY block + followup ref.
    primary_block, severity = _render_primary(
        target, primary_template, enr, primary_event)
    followup_block = _render_followup(target, cfg)

    # STEP 7 — ASSEMBLE + SHRINK (surrounding → related → stage).
    system = build_system_prompt()
    budget = cfg.working_memory_budget_tokens

    def assemble(sur, rel, stg):
        return assemble_user_prompt(
            kb=kb_block, stage=stg, primary=primary_block,
            surrounding=sur, related=rel, followup=followup_block)

    user = assemble(surrounding_block, related_block, stage_block)
    if estimate_tokens(system) + estimate_tokens(user) > budget:
        # Shrink surrounding first: halve the kept cap until it fits or 0.
        cap = c.max_surrounding_events_kept
        while (cap > 0 and surrounding_block is not None and
               estimate_tokens(system) + estimate_tokens(user) > budget):
            cap = cap // 2
            surrounding_block, surrounding_evs = _gather_surrounding(
                target, mem, focal, cfg, keep_cap=cap or 1)
            if cap == 0:
                surrounding_block, surrounding_evs = None, []
            user = assemble(surrounding_block, related_block, stage_block)
        # Then drop related templates entirely.
        if estimate_tokens(system) + estimate_tokens(user) > budget:
            related_block, related_ids = "(omitted for budget)", []
            user = assemble(surrounding_block, related_block, stage_block)
        # Then trim the stage summary to its first line.
        if estimate_tokens(system) + estimate_tokens(user) > budget:
            stage_block = stage_block.split("\n")[0] + " …(trimmed)"
            user = assemble(surrounding_block, related_block, stage_block)

    # STEP 8 — METADATA.
    provided = {e.line_no for e in surrounding_evs}
    rel_events = sorted(provided | (
        {primary_event.line_no} if primary_event else set()))
    rel_templates = sorted(set(related_ids) | (
        {primary_tid} if primary_tid is not None else set()))
    if provided:
        line_range = (min(provided), max(provided))
    elif primary_template is not None:
        line_range = (primary_template.first_line, primary_template.last_line)
    elif primary_event is not None:
        line_range = (primary_event.line_no, primary_event.line_span[1])
    else:
        line_range = None

    return BuiltContext(
        system=system, user=user,
        related_event_ids=rel_events, related_template_ids=rel_templates,
        provided_lines=provided, kb_ref_ids=kb_ids,
        kb_match=kb_match, msg_id_known=msg_known,
        primary_parser_conf=primary_parser_conf, kb_empty=kb.is_empty(),
        stage=stage, severity=severity, line_range=line_range,
        primary_template_id=primary_tid, primary_line=focal,
        total_lines=mem.total_lines(),
        _sections={"kb": kb_block, "stage": stage_block,
                   "primary": primary_block, "surrounding": surrounding_block,
                   "related": related_block, "followup": followup_block})


def with_additional_context(built: BuiltContext, around_line: int,
                            reason: str, mem: EpisodicMemory,
                            cfg: AnalysisConfig) -> BuiltContext:
    """§7.1: a second prompt = the same structure plus a new
    [ADDITIONAL CONTEXT REQUESTED] section built by the §4.2-step-5
    algorithm around the requested line. Lines added here also become valid
    ``evidence_event_lines`` for the §8.2 cross-ref."""
    c = cfg.context
    win = mem.events_in_window(
        around_line - c.surrounding_events_window_before,
        around_line + c.surrounding_events_window_after)
    rendered = "\n".join(
        _render_event(e, c.event_body_chars) for e in win) or "(none)"
    extra = f"(requested: line {around_line}; reason: {reason})\n{rendered}"

    s = built._sections
    user = assemble_user_prompt(
        kb=s["kb"], stage=s["stage"], primary=s["primary"],
        surrounding=s["surrounding"], related=s["related"],
        followup=s["followup"], additional=extra)

    new_provided = built.provided_lines | {e.line_no for e in win}
    new_rel_events = sorted(set(built.related_event_ids) |
                            {e.line_no for e in win})
    return BuiltContext(
        system=built.system, user=user,
        related_event_ids=new_rel_events,
        related_template_ids=built.related_template_ids,
        provided_lines=new_provided, kb_ref_ids=built.kb_ref_ids,
        kb_match=built.kb_match, msg_id_known=built.msg_id_known,
        primary_parser_conf=built.primary_parser_conf,
        kb_empty=built.kb_empty, stage=built.stage,
        severity=built.severity, line_range=built.line_range,
        primary_template_id=built.primary_template_id,
        primary_line=built.primary_line, total_lines=built.total_lines,
        _sections=s)
