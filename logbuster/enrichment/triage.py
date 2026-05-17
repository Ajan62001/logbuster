"""Triage — §4 of enrichment_design.md.

Decides, per ``Template``, whether it earns an LLM call. Pure and
side-effect-free: ``(should_enrich, reason)``. The reason string is recorded
on the resulting ``Enrichment`` (the SKIPPED reason) and in the audit log so
"why wasn't this enriched" is always answerable (§4.3).

Rules are applied strictly in the §4 order: overrides → always-enrich →
skip → default-skip. "Always enrich" wins over every skip rule, so an ERROR
banner is still enriched.
"""

from __future__ import annotations

from ..clustering.template import Template
from ..schema import Severity
from .config import EnrichmentConfig

_ERROR_SEVERITIES = {Severity.FATAL.value, Severity.ERROR.value}
_LOW_SEVERITIES = {Severity.INFO.value, Severity.NOTE.value,
                   Severity.DEBUG.value}
# §4.2: parser tags that mark a template as structurally uninteresting.
_SKIP_TAGS = {"banner", "table"}


def dominant_severity(t: Template) -> str | None:
    """The template's majority severity — the same notion clustering uses to
    set ``is_error_template`` (template.py ``_finalize``). ``None`` only for
    the degenerate empty-distribution case.
    """
    if not t.severity_distribution:
        return None
    return max(t.severity_distribution,
               key=t.severity_distribution.get)


def triage(t: Template, cfg: EnrichmentConfig,
           kb_known_message_ids: set[str] | None = None) -> tuple[bool, str]:
    """Return ``(should_enrich, reason)`` for one template.

    ``kb_known_message_ids`` is the §4.1 hook: a template whose message_id is
    *absent* from the knowledge base is a KB-enrichment candidate and is
    always enriched. The KB itself lives in the Analysis layer (out of scope
    here), so when the caller passes ``None`` that rule is simply inactive —
    faithful to the design without inventing a KB.
    """
    # --- §4.4 overrides (bypass triage) -------------------------------
    if cfg.enrich_none:
        return False, "enrich-none"
    if cfg.enrich_all:
        return True, "enrich-all"

    sev = dominant_severity(t)

    # --- §4.1 always enrich (checked before any skip) -----------------
    if sev in _ERROR_SEVERITIES:
        return True, "severity-error"
    if sev == Severity.WARN.value and \
            t.event_count >= cfg.triage.warn_count_threshold:
        return True, "warn-volume"
    if t.is_high_volume or t.event_count > cfg.triage.high_volume_threshold:
        return True, "high-volume"
    if kb_known_message_ids is not None and t.message_id_distribution:
        if any(mid not in kb_known_message_ids
               for mid in t.message_id_distribution):
            return True, "kb-unknown"

    # --- §4.2 skip by default -----------------------------------------
    tags = getattr(t, "tags", None)  # clustering may aggregate tags later
    if tags and _SKIP_TAGS & set(tags):
        return False, "tagged-noise"
    masked_len = len((t.template_str or "").strip())
    if masked_len < cfg.triage.min_template_str_length:
        return False, "short-template"
    if sev in _LOW_SEVERITIES and \
            t.event_count < cfg.triage.warn_count_threshold:
        return False, "low-severity-low-volume"
    if sev == Severity.WARN.value:  # WARN below threshold (passed §4.1)
        return False, "warn-low-volume"

    # §4.2/§4.3: the long informational tail — default is skip, recorded.
    return False, "no-trigger"
