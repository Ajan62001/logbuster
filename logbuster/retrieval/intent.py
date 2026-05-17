"""Step 1 — Intent parsing — §4 of retrieval_design.md.

Heuristic-first (§4.1). The LLM is the *single optional* call (§4.2),
invoked only on the ambiguity condition, for pure translation — it never
retrieves, ranks, or answers. An invalid/failed call degrades to the
heuristic parse (still functional). This is the entire LLM footprint of
retrieval; nothing here loops.

Transport is reused from the enrichment layer (``LLMClient`` / ``OllamaClient``
/ error types) exactly as analysis reuses it — the intent ``LLMConfig`` is
attribute-compatible, so nothing is duplicated and the layer runs with no
model when the call is disabled or fails.
"""

from __future__ import annotations

import json
import re

from ..analysis.validation import strip_wrappers
from ..enrichment.llm import LLMClient, LLMError
from .config import RetrievalConfig
from .memory import RetrievalMemory
from .schema import StructuredIntent, validate_intent, SchemaError

# §4.1 closed lexicons.
_MSG_ID = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")
_SEV_WORDS = {
    "fatal": "FATAL", "crash": "FATAL", "crashed": "FATAL", "died": "FATAL",
    "abort": "FATAL", "aborted": "FATAL",
    "error": "ERROR", "errors": "ERROR", "failed": "ERROR",
    "failure": "ERROR", "fail": "ERROR", "broke": "ERROR",
    "warning": "WARN", "warnings": "WARN", "warn": "WARN",
}
_TIME_WORDS = {
    "start": "start", "beginning": "start", "first": "first",
    "initially": "start", "end": "end", "last": "last", "final": "end",
    "finally": "end", "before": "before", "after": "after",
}
_FOLLOWUP_DEIXIS = {"it", "that", "this", "those", "these", "they", "them",
                    "its", "their"}
_FOLLOWUP_PHRASES = ("tell me more", "more about", "what about", "go on",
                     "elaborate", "and then", "continue", "expand on",
                     "say more", "explain that", "more detail")
# Bare pronoun-only follow-ups ("why?", "how?", "and?", "so?").
_BARE_FOLLOWUP = {"why", "how", "and", "so", "more", "ok", "then"}

# §4.3: a request for a design metric/judgment with no error/event semantics.
_METRIC_WORDS = ("gate count", "how many gates", "cell count", "area",
                 "utilization", "wns", "tns", "slack", "power consumption",
                 "die size", "netlist size", "instance count")
_JUDGMENT = ("is my", "is the", "are my", "how good", "good enough",
             "quality of", "is it good", "looks good", "acceptable")
_LOG_SEMANTICS = ("error", "fail", "warn", "fatal", "crash", "why", "abort",
                  "violation", "missing", "stuck", "hang", "timeout",
                  "exception", "what happened", "what went wrong")

_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "what", "why", "how", "when", "where", "which",
    "who", "to", "of", "in", "on", "at", "for", "with", "and", "or", "but",
    "if", "then", "this", "that", "these", "those", "it", "its", "my", "me",
    "i", "we", "you", "tell", "show", "give", "about", "any", "all", "some",
    "there", "here", "happened", "happen", "go", "get", "got", "see", "look",
    "can", "could", "would", "should", "please", "did", "have", "has", "had",
}
_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9_]+")


def _heuristic(question: str, stages: set[str]) -> StructuredIntent:
    """§4.1 — closed-set string matching, no LLM."""
    q = question.strip()
    ql = q.lower()
    consumed: set[str] = set()

    # message_id: a literal token like ENCSP-1100.
    mid_m = _MSG_ID.search(q)
    message_id = mid_m.group(0) if mid_m else None
    if message_id:
        consumed.add(message_id.lower())

    # stage: closed set from the log's detected stages.
    stage = None
    for s in sorted(stages, key=len, reverse=True):
        if s and re.search(rf"\b{re.escape(s.lower())}\b", ql):
            stage = s
            consumed.add(s.lower())
            break

    # severity floor + time hint: word lookups.
    severity_floor = None
    time_hint = None
    toks = _WORD.findall(ql)
    for tok in toks:
        if severity_floor is None and tok in _SEV_WORDS:
            severity_floor = _SEV_WORDS[tok]
            consumed.add(tok)
        if time_hint is None and tok in _TIME_WORDS:
            time_hint = _TIME_WORDS[tok]
            consumed.add(tok)

    keywords = [t for t in toks
                if t not in _STOPWORDS and t not in consumed and len(t) > 2]
    # Preserve order, dedupe.
    seen: set[str] = set()
    keywords = [k for k in keywords if not (k in seen or seen.add(k))]

    # is_followup: deixis with no new nouns (§4.1). A bare interrogative
    # ("why?") or a "tell me more"-class phrase, or pronoun-only with no
    # surviving content keywords.
    is_followup = (
        any(p in ql for p in _FOLLOWUP_PHRASES)
        or (len(toks) <= 2 and set(toks) & (_BARE_FOLLOWUP | _FOLLOWUP_DEIXIS))
        or (not keywords and bool(set(toks) & _FOLLOWUP_DEIXIS)))

    # §4.3 unanswerable: a metric/judgment ask with no error/event semantics.
    has_metric = (any(m in ql for m in _METRIC_WORDS)
                  or any(j in ql for j in _JUDGMENT))
    has_log_sem = any(s in ql for s in _LOG_SEMANTICS)
    unanswerable = has_metric and not has_log_sem

    return StructuredIntent(
        keywords=keywords, stage=stage, severity_floor=severity_floor,
        message_id=message_id, time_hint=time_hint,
        focus=re.sub(r"\s+", " ", q).strip().rstrip("?.!").lower(),
        is_followup=bool(is_followup),
        unanswerable_from_log=bool(unanswerable), llm_assisted=False)


def _is_ambiguous(intent: StructuredIntent, cfg: RetrievalConfig) -> bool:
    """§4.2 condition: no stage, no message_id, no severity, and a vague,
    wordy question (≥ threshold residual keywords)."""
    return (intent.stage is None and intent.message_id is None
            and intent.severity_floor is None
            and not intent.unanswerable_from_log
            and len(intent.keywords)
            >= cfg.intent.ambiguity_keyword_threshold)


_LLM_SYSTEM = (
    "You translate an EDA-log question into a strict JSON intent object. "
    "You do NOT answer the question or retrieve anything — translation only.")


def _llm_prompt(question: str, stages: set[str]) -> str:
    return (
        f"Question: {question}\n"
        f"Known log stages: {sorted(stages) or 'none'}\n\n"
        "Return ONE JSON object, nothing else, with keys:\n"
        '  "keywords": [content words], "stage": stage name or null,\n'
        '  "severity_floor": one of FATAL/ERROR/WARN or null,\n'
        '  "message_id": a literal id or null, "time_hint": '
        'start/end/before/after or null,\n'
        '  "focus": one-line restatement,\n'
        '  "unanswerable_from_log": true if it asks for a metric/judgment '
        "the log does not contain.\n"
        "JSON only. No prose, no fences.")


def _from_llm_json(raw: str, fallback: StructuredIntent) -> StructuredIntent:
    """Validate the §4.2 response against the dataclass; any failure ⇒ the
    heuristic ``fallback`` (degraded but functional, §4.2 / §13)."""
    s = strip_wrappers(raw)
    if not s:
        return fallback
    try:
        obj = json.loads(s)
    except ValueError:
        return fallback
    if not isinstance(obj, dict):
        return fallback
    kws = obj.get("keywords")
    kws = [k for k in kws if isinstance(k, str)] if isinstance(kws, list) \
        else fallback.keywords
    sev = obj.get("severity_floor")
    th = obj.get("time_hint")
    intent = StructuredIntent(
        keywords=kws,
        stage=obj.get("stage") if isinstance(obj.get("stage"), str) else None,
        severity_floor=sev if isinstance(sev, str) else None,
        message_id=(obj.get("message_id")
                    if isinstance(obj.get("message_id"), str) else None),
        time_hint=th if isinstance(th, str) else None,
        focus=(obj.get("focus") if isinstance(obj.get("focus"), str)
               else fallback.focus),
        is_followup=fallback.is_followup,   # deixis is a heuristic call
        unanswerable_from_log=bool(obj.get("unanswerable_from_log", False)),
        llm_assisted=True)
    try:
        validate_intent(intent)
    except SchemaError:
        return fallback                     # §4.2: invalid ⇒ fall back
    return intent


def parse_intent(question: str, mem: RetrievalMemory,
                 cfg: RetrievalConfig,
                 client: LLMClient | None = None) -> StructuredIntent:
    """Step 1. Heuristic parse; one optional bounded LLM call only on the
    §4.2 ambiguity condition (and only if enabled and a client is
    available). The call is pure translation, validated, with a clean
    heuristic fallback — the entire LLM footprint of retrieval."""
    stages = set(mem.file_meta().stages_detected or [])
    intent = _heuristic(question, stages)
    if (cfg.intent.llm_disambiguation and client is not None
            and _is_ambiguous(intent, cfg)):
        try:
            raw = client.complete(_LLM_SYSTEM, _llm_prompt(question, stages))
        except LLMError:
            return intent                   # §13: unreachable ⇒ heuristic
        return _from_llm_json(raw, intent)
    return intent
