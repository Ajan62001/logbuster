"""Output validation — §8 of analysis_design.md.

"The LLM is fallible. The frame around it is not." (design principle 2)
Three gates, in order, each with a distinct §8.4 consequence:

* §8.1 schema   — parse + required fields + coercions. A hard violation is
  ``schema_fail`` → the layer does ONE reformat retry, then marks failed.
* §8.2 cross-ref — phantom ``kb_references`` / ``evidence_event_lines`` are
  *stripped and logged*, never a failure (a hallucinated citation shouldn't
  sink an otherwise-grounded finding; it just doesn't get to count).
* §8.3 quality  — ungrounded / empty / duplicate ⇒ ``quality_fail``. NO
  retry: "quality issues don't fix with retry" (§8.4).

This module is pure: it never calls the LLM or storage. The layer owns the
retry/halt policy (§8.4) so it lives in one place, exactly as enrichment
keeps degradation in its layer.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .config import AnalysisConfig
from .context import BuiltContext
from .memory import KnowledgeBase
from .schema import ACTION_MAX, SUMMARY_MAX, TITLE_MAX

_REQUIRED = ("title", "summary", "hypothesis", "suggested_actions",
             "kb_references", "self_confidence", "evidence_event_lines")
_SELF_CONF = ("high", "medium", "low")
_PUNCT = re.compile(r"[^a-z0-9 ]+")
_WS = re.compile(r"\s+")


def normalize_hypothesis(text: str) -> str:
    """§8.3 duplicate detection key: case/space/punctuation-insensitive so a
    model that re-emits the same generic sentence with cosmetic tweaks is
    still caught."""
    return _WS.sub(" ", _PUNCT.sub("", text.lower())).strip()


def strip_wrappers(text: str) -> str:
    """§8.1: tolerate ```json fences / a prose line, then fall back to the
    first ``{`` … last ``}`` span (the object analogue of the enrichment
    validator's array recovery)."""
    s = text.strip()
    if s.startswith("```"):
        s = s[3:]
        if s[:4].lower() == "json":
            s = s[4:]
        end = s.rfind("```")
        if end != -1:
            s = s[:end]
        s = s.strip()
    if not s.startswith("{"):
        i, j = s.find("{"), s.rfind("}")
        if i != -1 and j != -1 and j > i:
            s = s[i:j + 1]
    return s.strip()


@dataclass
class ValidatedResponse:
    # exactly one of these outcomes:
    outcome: str = "ok"                 # ok | parse_fail | schema_fail
    #                                     | quality_fail
    reason: str = ""                    # why, for retry message / audit
    fields: dict = field(default_factory=dict)   # built-Finding inputs
    notes: list[str] = field(default_factory=list)  # §8.2 strip audit


def _as_str_list(v) -> list[str] | None:
    if not isinstance(v, list):
        return None
    return [x for x in v if isinstance(x, str)]


def validate_response(raw: str, built: BuiltContext, kb: KnowledgeBase,
                      cfg: AnalysisConfig,
                      seen_hypotheses: set[str]) -> ValidatedResponse:
    """Run §8.1 → §8.2 → §8.3 for one LLM response."""
    r = ValidatedResponse()

    # --- §8.1 parse -----------------------------------------------------
    s = strip_wrappers(raw)
    if not s:
        r.outcome, r.reason = "parse_fail", "empty-response"
        return r
    try:
        obj = json.loads(s)
    except ValueError as e:
        r.outcome, r.reason = "parse_fail", f"json-parse:{e}"
        return r
    if not isinstance(obj, dict):
        r.outcome, r.reason = "schema_fail", "not-an-object"
        return r
    missing = [k for k in _REQUIRED if k not in obj]
    if missing:
        r.outcome = "schema_fail"
        r.reason = f"missing-fields:{','.join(missing)}"
        return r

    # --- §8.1 typed extraction + silent coercions ----------------------
    if not isinstance(obj["hypothesis"], str):
        r.outcome, r.reason = "schema_fail", "hypothesis-not-string"
        return r
    actions = _as_str_list(obj["suggested_actions"])
    if actions is None:
        r.outcome, r.reason = "schema_fail", "suggested_actions-not-list"
        return r
    kb_refs = _as_str_list(obj["kb_references"])
    if kb_refs is None:
        r.outcome, r.reason = "schema_fail", "kb_references-not-list"
        return r
    ev_lines_raw = obj["evidence_event_lines"]
    if not isinstance(ev_lines_raw, list):
        r.outcome, r.reason = "schema_fail", "evidence_event_lines-not-list"
        return r

    title = str(obj["title"])[:TITLE_MAX]              # silent truncate §8.1
    summary = str(obj["summary"])[:SUMMARY_MAX]        # silent truncate §8.1
    hypothesis = obj["hypothesis"].strip()
    self_conf = obj["self_confidence"]
    if self_conf not in _SELF_CONF:                    # §8.1 → "low"
        r.notes.append(f"self_confidence {self_conf!r} → low")
        self_conf = "low"
    # suggested_actions: per-item truncate, cap to the configured max.
    actions = [a[:ACTION_MAX] for a in actions if a.strip()]
    actions = actions[:cfg.quality.max_suggested_actions]

    # alternatives (optional): keep only well-formed {hypothesis, reason}.
    alts = []
    for a in (obj.get("alternatives") or []):
        if (isinstance(a, dict) and isinstance(a.get("hypothesis"), str)
                and isinstance(a.get("reason"), str) and a["hypothesis"]):
            alts.append((a["hypothesis"], a["reason"]))

    # needs_more_context (optional): shape-check only; the layer enforces
    # the §7.1 line-validity / reason-non-empty rules and the one-round cap.
    nmc = None
    raw_nmc = obj.get("needs_more_context")
    if isinstance(raw_nmc, dict):
        al = raw_nmc.get("around_line")
        rs = raw_nmc.get("reason")
        if isinstance(al, int) and not isinstance(al, bool) and \
                isinstance(rs, str) and rs.strip():
            nmc = {"around_line": al, "reason": rs.strip()}

    # --- §8.2 cross-reference: strip phantoms, log, never fail ----------
    good_refs, bad_refs = [], []
    for ref in kb_refs:
        (good_refs if kb.exists(ref) else bad_refs).append(ref)
    if bad_refs:
        r.notes.append(f"stripped phantom kb_references: {bad_refs}")

    good_lines, bad_lines = [], []
    for ln in ev_lines_raw:
        if isinstance(ln, bool) or not isinstance(ln, int):
            bad_lines.append(ln)
        elif ln in built.provided_lines:
            good_lines.append(ln)
        else:
            bad_lines.append(ln)
    if bad_lines:
        r.notes.append(f"stripped phantom evidence_event_lines: {bad_lines}")

    # --- §8.3 quality gates: reject, NO retry --------------------------
    if len(hypothesis) < cfg.quality.min_hypothesis_chars:
        r.outcome = "quality_fail"
        r.reason = (f"hypothesis too short "
                    f"({len(hypothesis)}<{cfg.quality.min_hypothesis_chars})")
        return r
    if not actions:
        r.outcome, r.reason = "quality_fail", "suggested_actions empty"
        return r
    norm = normalize_hypothesis(hypothesis)
    if cfg.quality.reject_duplicate_hypotheses and norm in seen_hypotheses:
        r.outcome = "quality_fail"
        r.reason = "duplicate hypothesis (generic template response)"
        return r

    r.fields = {
        "title": title, "summary": summary, "hypothesis": hypothesis,
        "suggested_actions": actions, "kb_references": good_refs,
        "self_confidence": self_conf, "alternatives": alts,
        "evidence_event_lines": good_lines, "needs_more_context": nmc,
        "_norm_hypothesis": norm,
    }
    return r
