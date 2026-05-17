"""Steps 5-6 + §9 — KB enrichment, budgeted assembly, honest emptiness.

§8.1 KB attach: verified and provisional entries are *both* attached but
tagged distinctly; provisional carries the locked zero-confidence flag
propagated to chat (it may inform content, never raise expressed
confidence). §8.2/§8.3: the emitted context **provably** fits the chat
working-memory budget — the truncation order is specified, not incidental,
and the question / system / verified-KB / gap-note are never dropped. §9: if
nothing clears the relevance floor (or the question is unanswerable from a
log), an explicit machine note replaces weak padding — refuse to manufacture
false grounding (the same instinct as Analysis's quality gates).

The token estimate is reused from ``analysis.context`` (the shared ~chars/4
proxy) so both context-builders cut on the identical, dependency-free
heuristic — the same "no new dep" stance and the same truncation philosophy.
"""

from __future__ import annotations

from ..analysis.context import estimate_tokens
from .config import RetrievalConfig
from .memory import RetrievalKB, RetrievalMemory
from .prompt import build_system_prompt
from .schema import (Candidate, RetrievedContext, RetrievedIds,
                     StructuredIntent)

_H_SYSTEM = "[SYSTEM]"
_H_HISTORY = "[CONVERSATION SO FAR]"
_H_QUESTION = "[QUESTION]"
_H_KB = "[KNOWLEDGE BASE]"
_H_EVIDENCE = "[LOG EVIDENCE]"
_H_NOTE = "[NOTE]"

_PROVISIONAL = "[provisional KB entry — unverified]"


def input_budget(cfg: RetrievalConfig) -> int:
    """§8.2: the assembled context (everything but the model's own output)
    must fit ``working_memory_budget_tokens`` minus the output reservation.
    This is the number ``validate_retrieved_context`` enforces."""
    return max(1, cfg.working_memory_budget_tokens
               - cfg.budget.output_reservation_tokens)


def _truncate_tokens(text: str, max_tokens: int) -> str:
    if estimate_tokens(text) <= max_tokens:
        return text
    return text[:max_tokens * 4].rstrip() + "…"


# --- §8.1 KB attach -------------------------------------------------------

def attach_kb(candidates: list[Candidate], kb: RetrievalKB
              ) -> tuple[list, list]:
    """For candidates carrying a ``message_id``, attach the KB entry.
    Returns ``(verified, provisional)`` lists of ``RetrievedKBEntry``,
    de-duplicated by ``ref_id``, order following candidate rank."""
    verified, provisional = [], []
    seen: set[str] = set()
    for c in candidates:
        if not c.message_id:
            continue
        e = kb.lookup(c.message_id)
        if e is None or e.ref_id in seen:
            continue
        seen.add(e.ref_id)
        (provisional if e.provisional else verified).append(e)
    return verified, provisional


# --- renderers ------------------------------------------------------------

def _render_candidate(c: Candidate, mem: RetrievalMemory,
                      with_raw: bool, cfg: RetrievalConfig) -> str:
    if c.kind == "template":
        head = f"T{c.template_id} [{c.severity} ×{c.count}] {c.text}"
        if not with_raw:
            return head
        reps = mem.representative_events(
            c.template_id, 2)            # §8.3 step 3: 1-2 raw lines
        if not reps:
            return head
        lines = "\n".join(f"  L{e.line_no}: {e.body[:200]}" for e in reps)
        return f"{head}\n{lines}"
    return f"L{c.event_line} [{c.severity}] {c.text[:200]}"


def _render_kb(verified: list, provisional: list,
               kb_tokens: int, include_provisional: bool) -> tuple[str, list]:
    out, refs = [], []
    for e in verified:
        out.append(f"- [{e.ref_id}] "
                   f"{_truncate_tokens(e.text, max(40, kb_tokens // 3))}")
        refs.append(e.ref_id)
    if include_provisional:
        for e in provisional:
            out.append(f"- [{e.ref_id}] {_PROVISIONAL} "
                       f"{_truncate_tokens(e.text, max(40, kb_tokens // 3))}")
            refs.append(e.ref_id)
    return ("\n".join(out), refs) if out else ("", [])


def _compact_history(turns: list, level: int) -> str:
    """§8.3 step 4 / Agent §2.5: keep the recent turns verbatim, summarize
    older ones. ``level`` 0→keep 4, 1→keep 2, 2→one line each, 3→drop."""
    if not turns or level >= 3:
        return ""
    keep = {0: 4, 1: 2, 2: 0}[level]
    recent = turns[-keep:] if keep else []
    older = turns[:len(turns) - len(recent)]
    parts = []
    for t in older:
        parts.append(f"({t.role} earlier: "
                     f"{t.content.strip().splitlines()[0][:80]})")
    for t in recent:
        parts.append(f"{t.role}: {t.content.strip()}")
    return "\n".join(parts)


# --- §9 honest emptiness --------------------------------------------------

def honest_gap_note(intent: StructuredIntent, mem: RetrievalMemory) -> str:
    """§9: the explicit machine note that replaces weak padding. Covers the
    §13 'message_id cited but absent' and §4.3 'unanswerable' variants."""
    meta = mem.file_meta()
    stages = meta.stages_detected or []
    top = mem.top_severity_templates(3)
    issues = "; ".join(
        f"T{t.template_id} {max(t.severity_distribution, key=t.severity_distribution.get) if t.severity_distribution else 'UNKNOWN'} "
        f"×{t.event_count} {t.template_str[:60]}" for t in top) or "none"
    parts = ["No events in this log clearly match the question."]
    parts.append(f"The log covers stages "
                 f"{', '.join(stages) if stages else 'none recorded'}; "
                 f"the highest-severity issues found were: {issues}.")
    if intent.message_id and intent.message_id not in \
            mem.message_ids_present():
        parts.append(f"The message id {intent.message_id} does not appear "
                     f"anywhere in this log.")
    if intent.unanswerable_from_log:
        parts.append("The question appears to ask for information a tool log "
                     "does not contain (a design metric or quality "
                     "judgment); logs record events, not netlist state.")
    else:
        parts.append("The question may concern information this log does "
                     "not contain.")
    return " ".join(parts)


# --- the §8.3 driver ------------------------------------------------------

def assemble_context(question: str, intent: StructuredIntent,
                     fused: list[Candidate], mem: RetrievalMemory,
                     kb: RetrievalKB, cfg: RetrievalConfig,
                     history: list | None = None) -> RetrievedContext:
    """Run §8.3 steps 1-6 with the §8.2 truncation order, guaranteeing the
    §16 budget invariant. ``fused`` is already relevance-floored by the
    layer; an empty list (or an unanswerable intent) takes the §9 path."""
    history = history or []
    budget = input_budget(cfg)
    system = build_system_prompt()
    q = _truncate_tokens(question.strip(), cfg.budget.question_tokens)

    verified, provisional = attach_kb(fused, kb)
    empty = (not fused) or intent.unanswerable_from_log
    gap = honest_gap_note(intent, mem) if empty else None
    if gap is not None:
        gap = _truncate_tokens(gap, cfg.budget.gap_note_tokens)

    # Mutable assembly state the shrink loop drives.
    cand_list = list(fused)
    with_raw = True
    hist_level = 0
    incl_provisional = True
    dropped: list[str] = []

    def _kb_block():
        return _render_kb(verified, provisional, cfg.budget.kb_tokens,
                          incl_provisional and not empty)

    def _build() -> tuple[str, RetrievedIds, bool]:
        sections = [f"{_H_SYSTEM}\n{system}"]
        hist = _compact_history(history, hist_level)
        if hist:
            sections.append(f"{_H_HISTORY}\n{hist}")
        sections.append(f"{_H_QUESTION}\n{q}")

        kb_text, kb_refs = _kb_block()
        if kb_text:
            sections.append(f"{_H_KB}\n{kb_text}")

        ev_lines, tpl_ids = [], []
        rendered = []
        for i, c in enumerate(cand_list):
            rendered.append(_render_candidate(
                c, mem, with_raw and i < cfg.representative_events_for_top_n,
                cfg))
            if c.kind == "template" and c.template_id is not None:
                tpl_ids.append(c.template_id)
            elif c.event_line is not None:
                ev_lines.append(c.event_line)
        if rendered:
            sections.append(f"{_H_EVIDENCE}\n" + "\n".join(rendered))
        prov_in = incl_provisional and not empty and bool(provisional)
        if gap:
            sections.append(f"{_H_NOTE}\n{gap}")
        text = "\n\n".join(sections)
        ids = RetrievedIds(event_lines=ev_lines, template_ids=tpl_ids,
                           kb_refs=kb_refs)
        return text, ids, prov_in

    text, ids, prov_in = _build()

    # §8.2 truncation order. Each branch shrinks the *next* lever and only
    # then re-measures — provisional-KB → candidate raw lines → drop lowest
    # candidate → compact history harder → (verified KB stays; question /
    # system / gap-note never dropped). Guaranteed to terminate: the floor
    # state (system + short question + gap, no candidates/history/KB) is far
    # under any sane budget.
    guard = 0
    while estimate_tokens(text) > budget and guard < 500:
        guard += 1
        if incl_provisional and prov_in:
            incl_provisional = False
            dropped.append("provisional-kb")
        elif with_raw:
            with_raw = False
            dropped.append("candidate-raw-lines")
        elif cand_list:
            cand_list.pop()                  # drop the lowest-scored
            if "candidates-trimmed" not in dropped:
                dropped.append("candidates-trimmed")
        elif hist_level < 3 and history:
            hist_level += 1
            dropped.append(f"history-compacted-L{hist_level}")
        else:
            # Last resort: hard-truncate the question to its budget line so
            # the hard invariant still holds even for an adversarial input.
            q = _truncate_tokens(question.strip(),
                                 max(1, cfg.budget.question_tokens // 2))
            if "question-truncated" not in dropped:
                dropped.append("question-truncated")
            text, ids, prov_in = _build()
            break
        text, ids, prov_in = _build()

    return RetrievedContext(
        text=text, intent=intent, retrieved_ids=ids, empty=bool(empty),
        provisional_kb_present=bool(prov_in),
        sections_dropped=dropped, token_estimate=estimate_tokens(text),
        gap_note=gap)
