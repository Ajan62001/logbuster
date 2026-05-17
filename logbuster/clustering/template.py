"""The Template catalog — §4 of clustering_design.md.

The catalog is this layer's primary product: downstream layers query it far
more than individual events. No other layer constructs ``Template`` objects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..schema import Event, Severity

# §4 invariant: sum(stage_distribution) must equal event_count, and keys are
# never null. Events with no stage (always the case for the generic parser)
# are bucketed under this non-null sentinel rather than dropped.
NO_STAGE = "<none>"

_ERROR_SEVERITIES = {Severity.ERROR.value, Severity.FATAL.value}


@dataclass
class Template:
    template_id: int
    tool: str
    template_str: str

    event_count: int = 0
    first_line: int = 0
    last_line: int = 0

    severity_distribution: dict[str, int] = field(default_factory=dict)
    stage_distribution: dict[str, int] = field(default_factory=dict)
    message_id_distribution: dict[str, int] = field(default_factory=dict)

    first_seen: datetime | None = None
    last_seen: datetime | None = None
    time_span_seconds: float | None = None

    drain3_cluster_id: int = 0

    is_error_template: bool = False
    is_warning_template: bool = False
    is_high_volume: bool = False
    spans_multiple_stages: bool = False

    # Filled later by the Enrichment layer — not by this layer.
    enriched_severity: str | None = None
    enriched_category: str | None = None
    enriched_description: str | None = None


class TemplateCatalog:
    """Incrementally maintained catalog, keyed by global ``template_id``."""

    def __init__(self, high_volume_threshold: int = 1000) -> None:
        self._t: dict[int, Template] = {}
        self._hi = high_volume_threshold

    def update(self, template_id: int, drain_cluster_id: int,
               template_str: str, event: Event) -> None:
        t = self._t.get(template_id)
        if t is None:
            t = Template(
                template_id=template_id,
                tool=event.tool,
                template_str=template_str,
                first_line=event.line_no,
                drain3_cluster_id=drain_cluster_id,
            )
            self._t[template_id] = t

        # Drain3 generalizes the template as it sees more members; keep the
        # latest mined form.
        t.template_str = template_str
        t.event_count += 1
        e1 = event.line_span[1]
        if e1 > t.last_line:
            t.last_line = e1

        sd = t.severity_distribution
        sv = event.severity.value
        sd[sv] = sd.get(sv, 0) + 1
        gd = t.stage_distribution
        st = event.stage or NO_STAGE
        gd[st] = gd.get(st, 0) + 1
        mid = event.message_id
        if mid is not None:
            md = t.message_id_distribution
            md[mid] = md.get(mid, 0) + 1

        ts = event.timestamp
        if ts is not None:
            if t.first_seen is None or ts < t.first_seen:
                t.first_seen = ts
            if t.last_seen is None or ts > t.last_seen:
                t.last_seen = ts

    def _finalize(self, t: Template) -> None:
        if t.severity_distribution:
            top = max(t.severity_distribution,
                      key=t.severity_distribution.get)
            t.is_error_template = top in _ERROR_SEVERITIES
            t.is_warning_template = top == Severity.WARN.value
        t.is_high_volume = t.event_count > self._hi
        t.spans_multiple_stages = sum(
            1 for k in t.stage_distribution if k != NO_STAGE
        ) > 1
        if t.first_seen is not None and t.last_seen is not None:
            t.time_span_seconds = (t.last_seen - t.first_seen).total_seconds()

    def snapshot(self) -> list[Template]:
        """Finalize flags (§4) and return templates ordered by id."""
        out = []
        for tid in sorted(self._t):
            t = self._t[tid]
            self._finalize(t)
            out.append(t)
        return out

    def get(self, template_id: int) -> Template | None:
        return self._t.get(template_id)

    def __len__(self) -> int:
        return len(self._t)
