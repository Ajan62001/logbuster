"""The Enrichment contract — §3 of enrichment_design.md.

Per-template structured labels produced on top of the clustering output.
Four semantic fields, plus status/provenance/failure. The set of enums is
*frozen* at v0.1 (§14): adding a category is a schema change, not a config
tweak. ``validate_enrichment`` is the §3 invariant tripwire — the same role
``validate_event`` plays for the parser.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from ..schema import Severity

# §3: free-text is length-capped at the LLM boundary; downstream never sees
# a longer string (truncation is silent, not a failure — §10).
DESCRIPTION_MAX = 200

# §6.2 / §7: the severities the LLM may return. Deliberately *not* the full
# Severity enum — the design's contract lists exactly these six and excludes
# UNKNOWN (a parser-only sentinel; the LLM must commit to a real severity).
ALLOWED_SEVERITIES: frozenset[str] = frozenset(
    s.value for s in Severity if s is not Severity.UNKNOWN
)


class SemanticCategory(Enum):
    SYNTAX_ERROR         = "syntax_error"          # Tcl/script parse failures
    CONSTRAINT_MISSING   = "constraint_missing"    # SDC, timing, design rules
    CONSTRAINT_VIOLATION = "constraint_violation"  # constraints exist, unmet
    RESOURCE_ERROR       = "resource_error"        # memory, disk, license
    LIBRARY_ISSUE        = "library_issue"         # tech libs, refs, links
    CONVERGENCE_FAILURE  = "convergence_failure"   # algorithm didn't converge
    DRC_VIOLATION        = "drc_violation"         # design rule check
    CONNECTIVITY_ISSUE   = "connectivity_issue"    # nets, drivers, loads
    TIMING_VIOLATION     = "timing_violation"      # setup/hold/slack
    POWER_ISSUE          = "power_issue"           # IR drop, EM, power
    CONFIG_ISSUE         = "config_issue"          # bad tool settings/switches
    PROGRESS             = "progress"              # informational progress
    SUMMARY              = "summary"               # end-of-stage stats
    BANNER               = "banner"                # tool banner / cmd echo
    UNKNOWN              = "unknown"               # LLM couldn't classify


class EnrichmentStatus(Enum):
    OK      = "ok"        # enriched successfully this run
    SKIPPED = "skipped"   # triage said don't enrich (§4.3)
    FAILED  = "failed"    # LLM error or schema violation (§7)
    CACHED  = "cached"    # served from cache (§8)


# Statuses that carry the four semantic fields. The §3 invariant is phrased
# in terms of these two; everything else must have the fields null.
_FILLED_STATUSES = {EnrichmentStatus.OK, EnrichmentStatus.CACHED}


@dataclass
class Enrichment:
    template_id: int
    status: EnrichmentStatus

    # Filled iff status in {OK, CACHED} (§3 invariant).
    confirmed_severity: str | None = None          # a Severity enum value
    semantic_category: SemanticCategory | None = None
    description: str | None = None                 # ≤ DESCRIPTION_MAX chars
    is_root_cause_indicator: bool | None = None    # likely cascade-initiator?

    # Provenance — always set by the layer.
    model_name: str = ""
    prompt_version: str = ""
    enriched_at: datetime | None = None
    cache_hit: bool = False

    # Filled iff status == FAILED (§3 / §10).
    failure_reason: str | None = None


class SchemaError(ValueError):
    """Raised by :func:`validate_enrichment` when a §3 invariant breaks."""


def validate_enrichment(e: Enrichment) -> None:
    """Assert the §3 "Schema invariants". Tests and the layer use this as a
    tripwire so a malformed record can never propagate downstream.

    - OK/CACHED  → all four semantic fields non-null, enums valid, desc ≤ cap.
    - SKIPPED    → all four null, no failure_reason.
    - FAILED     → all four null, failure_reason set.
    """
    if not isinstance(e.status, EnrichmentStatus):
        raise SchemaError(f"status must be EnrichmentStatus, got {e.status!r}")

    fields = (e.confirmed_severity, e.semantic_category,
              e.description, e.is_root_cause_indicator)

    if e.status in _FILLED_STATUSES:
        if any(v is None for v in fields):
            raise SchemaError(
                f"{e.status.value}: all four enrichment fields must be "
                f"non-null, got {fields!r}")
        if e.confirmed_severity not in ALLOWED_SEVERITIES:
            raise SchemaError(
                f"confirmed_severity {e.confirmed_severity!r} not one of "
                f"{sorted(ALLOWED_SEVERITIES)}")
        if not isinstance(e.semantic_category, SemanticCategory):
            raise SchemaError(
                f"semantic_category must be SemanticCategory, got "
                f"{e.semantic_category!r}")
        if not isinstance(e.is_root_cause_indicator, bool):
            raise SchemaError(
                f"is_root_cause_indicator must be bool, got "
                f"{e.is_root_cause_indicator!r}")
        if len(e.description) > DESCRIPTION_MAX:
            raise SchemaError(
                f"description exceeds {DESCRIPTION_MAX} chars "
                f"({len(e.description)}) — must be truncated at the LLM "
                f"boundary, not seen here")
        if e.failure_reason is not None:
            raise SchemaError(
                f"{e.status.value} must not carry a failure_reason")
    else:  # SKIPPED or FAILED
        if any(v is not None for v in fields):
            raise SchemaError(
                f"{e.status.value}: all four enrichment fields must be null, "
                f"got {fields!r}")
        if e.status is EnrichmentStatus.FAILED and not e.failure_reason:
            raise SchemaError("FAILED must carry a failure_reason")
        if e.status is EnrichmentStatus.SKIPPED and e.failure_reason:
            raise SchemaError("SKIPPED must not carry a failure_reason")
