"""Output validation — §7 of enrichment_design.md.

Structural only (§7.2): we never second-guess the *content* of a
classification, only that it is well-formed against the §3 schema. The
pipeline classifies an LLM response into three outcomes the layer acts on:

* ``whole_fail``  — unparseable / not an array / wrong length. The layer
  does the §5.4 stricter-retry → split → individual → FAILED degradation.
* ``good``        — per-template validated field dicts → OK records.
* ``bad``         — parsed but a specific template's object was malformed →
  §5.3 individual retry, then FAILED.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .schema import ALLOWED_SEVERITIES, DESCRIPTION_MAX, SemanticCategory

_CATEGORY_VALUES = {c.value for c in SemanticCategory}
_REQUIRED = ("id", "severity", "category", "description",
             "root_cause_indicator")


@dataclass
class ValidationResult:
    whole_fail: str | None = None          # reason; triggers §5.4 path
    good: dict[int, dict] = field(default_factory=dict)   # tid -> fields
    bad: dict[int, str] = field(default_factory=dict)     # tid -> reason


def strip_wrappers(text: str) -> str:
    """§7.1 step 1: some models wrap output in ```json fences or add a line
    of prose despite instructions. Strip fences, then fall back to the first
    ``[`` … last ``]`` span so a stray preamble doesn't fail the parse."""
    s = text.strip()
    if s.startswith("```"):
        s = s[3:]
        if s[:4].lower() == "json":
            s = s[4:]
        end = s.rfind("```")
        if end != -1:
            s = s[:end]
        s = s.strip()
    if not s.startswith("["):
        i, j = s.find("["), s.rfind("]")
        if i != -1 and j != -1 and j > i:
            s = s[i:j + 1]
    return s.strip()


def _validate_obj(obj: object, allowed_ids: set[int]) -> tuple[int | None,
                                                               dict | None,
                                                               str]:
    """Validate one classification object. Returns (tid, fields, reason);
    ``fields`` is None when invalid and ``reason`` says why."""
    if not isinstance(obj, dict):
        return None, None, "not-an-object"
    missing = [k for k in _REQUIRED if k not in obj]
    if missing:
        return None, None, f"missing-fields:{','.join(missing)}"

    # §7.1 step 8: id must be an int matching an input id.
    tid = obj["id"]
    if isinstance(tid, bool) or not isinstance(tid, int):
        return None, None, f"bad-id-type:{tid!r}"
    if tid not in allowed_ids:
        return tid, None, f"id-not-in-batch:{tid}"

    # §7.1 step 6: enum values.
    sev = obj["severity"]
    if sev not in ALLOWED_SEVERITIES:
        return tid, None, f"bad-severity:{sev!r}"
    cat = obj["category"]
    if cat not in _CATEGORY_VALUES:
        return tid, None, f"bad-category:{cat!r}"

    # §7.1 step 8: root_cause_indicator must be a real bool.
    rci = obj["root_cause_indicator"]
    if not isinstance(rci, bool):
        return tid, None, f"bad-rci-type:{rci!r}"

    desc = obj["description"]
    if not isinstance(desc, str):
        return tid, None, f"bad-description-type:{type(desc).__name__}"
    # §7.1 step 7 / §10: over-length is truncated silently, not a failure.
    desc = desc[:DESCRIPTION_MAX]

    return tid, {"severity": sev, "category": SemanticCategory(cat),
                 "description": desc, "root_cause_indicator": rci}, "ok"


def validate_response(raw: str, batch_ids: list[int]) -> ValidationResult:
    """Run the full §7.1 pipeline for one batch response."""
    res = ValidationResult()
    allowed = set(batch_ids)

    s = strip_wrappers(raw)
    if not s:
        res.whole_fail = "empty-response"        # §10 empty response
        return res
    try:
        data = json.loads(s)                     # §7.1 step 2
    except ValueError as e:
        res.whole_fail = f"json-parse:{e}"
        return res
    if not isinstance(data, list):               # §7.1 step 3
        res.whole_fail = "not-an-array"
        return res
    if len(data) != len(batch_ids):              # §7.1 step 4
        res.whole_fail = (f"count-mismatch:got {len(data)} "
                          f"want {len(batch_ids)}")
        return res

    # Count matched: validate per-object, attributing by id, falling back to
    # position when the id is unusable (small models sometimes drop/reorder).
    for i, obj in enumerate(data):
        tid, fields, reason = _validate_obj(obj, allowed)
        target = tid if tid in allowed else batch_ids[i]
        if fields is not None:
            res.good[target] = fields
        else:
            res.bad[target] = reason

    # Any input id neither classified nor flagged → individually retry it.
    for tid in batch_ids:
        if tid not in res.good and tid not in res.bad:
            res.bad[tid] = "missing-from-response"
    return res
