"""Prompt construction — §6 of enrichment_design.md.

One versioned prompt shape: [SYSTEM] role + contract + enum definitions,
[INPUT] templates with stable ids, [FORMAT] strict JSON + one-shot example.
No chain-of-thought is requested (§6.2) — we want classifications, not essays.

The enum lists are *generated from the schema enums* so the prompt and the
validator can never disagree about the allowed vocabulary. Changing the
prompt text bumps ``PROMPT_VERSION``, which is part of the cache key (§6.4,
§8.1) — old cache entries become unreachable automatically.
"""

from __future__ import annotations

import json

from ..clustering.template import Template
from .schema import ALLOWED_SEVERITIES, SemanticCategory
from .triage import dominant_severity

# §6.4: bump this whenever SYSTEM_TEMPLATE / the contract changes.
PROMPT_VERSION = "v1"

_CATEGORIES = [c.value for c in SemanticCategory]
_SEVERITIES = sorted(ALLOWED_SEVERITIES)

# §5.4: prepended verbatim on the stricter whole-batch retry.
STRICT_PREFIX = (
    "Your previous response was not valid JSON. Respond with VALID JSON "
    "ONLY — a single array, no preamble, no explanation, no markdown "
    "fences.\n\n"
)

SYSTEM_TEMPLATE = """\
You are an EDA log analyst. Classify each log template below.

OUTPUT FORMAT — return a JSON array of N objects, one per input template, in \
the same order. Each object must have exactly these fields:

  - "id": integer matching the input id
  - "severity": one of {severities}
  - "category": one of {categories}
  - "description": plain English, <= 200 chars, what this template means
  - "root_cause_indicator": true if this looks like a likely starting point
                            for a cascade of errors; false otherwise

Return ONLY the JSON array. No preamble, no explanation, no markdown fences.

EXAMPLE INPUT:
  Tool: innovus
  Templates:
    {{"id": 1, "parser_severity": "ERROR", "count": 45201,
     "template": "Net <NET> has DRC violation: <STR>"}}

EXAMPLE OUTPUT:
  [{{"id": 1, "severity": "ERROR", "category": "drc_violation",
    "description": "A net violates a design rule check during routing.",
    "root_cause_indicator": false}}]"""


def build_system_prompt() -> str:
    """The [SYSTEM]+[FORMAT] block. Stable for a given PROMPT_VERSION."""
    return SYSTEM_TEMPLATE.format(
        severities=json.dumps(_SEVERITIES),
        categories=json.dumps(_CATEGORIES),
    )


def template_to_input(t: Template) -> dict:
    """The §6.2 per-template input object. ``id`` is the global template_id
    (stable across runs via the preserved Drain3 tree)."""
    return {
        "id": t.template_id,
        "parser_severity": dominant_severity(t) or "UNKNOWN",
        "count": t.event_count,
        "template": t.template_str or "",
    }


def build_user_prompt(tool: str, templates: list[Template]) -> str:
    """The [CONTEXT]+[INPUT] block. A batch is single-tool by construction
    (§5.2), so the tool name is stated once for coherent context."""
    lines = [json.dumps(template_to_input(t)) for t in templates]
    body = "\n    ".join(lines)
    return (f"ACTUAL INPUT:\n  Tool: {tool}\n  Templates:\n    {body}\n\n"
            f"ACTUAL OUTPUT:")
