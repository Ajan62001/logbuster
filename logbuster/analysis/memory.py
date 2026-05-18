"""Memory access seam — §3.1, §14 of analysis_design.md.

The Analysis layer reaches episodic memory (events/templates/enrichments/
stages) and semantic memory (the KB) *via DAOs*. The Storage layer that
backs those DAOs with SQLite/Chroma is explicitly out of scope for this doc.

So, exactly like the LLM client (an ``LLMClient`` ABC with an ``Ollama``
reference and a ``Callable`` test seam) and the clustering ``Boom`` fake,
this module defines the *protocols* the layer codes against plus in-memory
reference implementations assembled from the frozen upstream products
(``Event`` / ``Template`` / ``Enrichment``). The whole analysis suite then
runs with no database and no model — the "fake the engine" stance the rest
of the codebase already takes. A real Storage-layer DAO is a drop-in: the
layer only ever round-trips opaque ids through these interfaces.

Reference-impl id convention: an event's id *is* its 1-indexed
``line_no``. That is the stable, render-faithful key the design itself uses
(§4.2 step 5 renders ``<line>:``; §8.1 validates ``evidence_event_lines`` as
line numbers). A SQLite-backed impl may use rowids instead — the layer
neither knows nor cares.
"""

from __future__ import annotations

import bisect
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

from ..clustering.template import NO_STAGE, Template
from ..enrichment.schema import Enrichment, EnrichmentStatus
from ..schema import Event, Severity

# §10.2 / §4.2 step 2: when the parser never assigned a stage.
UNKNOWN_STAGE = "unknown"

_WARN_PLUS = {Severity.WARN, Severity.ERROR, Severity.FATAL}


# --- value objects the DAOs hand back -------------------------------------

@dataclass
class KBEntry:
    """One semantic-memory entry (§4.2 step 3). ``ref_id`` is whatever the
    finding may cite in ``kb_references`` — a message id or a runbook id; it
    is what §8.2 cross-ref validation checks against."""

    ref_id: str
    text: str
    category: str | None = None     # a SemanticCategory value, if any
    stage: str | None = None
    message_id: str | None = None


@dataclass
class StageSummary:
    """§4.2 step 4. ``completed is None`` means "not knowable from this DAO"
    (the reference impl can only know it if told); the report distinguishes
    that from a definite "did not complete" (§10.2)."""

    stage: str
    event_count: int = 0
    template_count: int = 0
    severity_counts: dict[str, int] = field(default_factory=dict)
    first_warning: Event | None = None      # often the smoking gun (§4.2.4)
    start_line: int | None = None
    end_line: int | None = None
    completed: bool | None = None


@dataclass
class StageInfo:
    """Optional explicit stage metadata a richer caller can supply so the
    reference impl can report completion truthfully (§10.2)."""

    name: str
    start_line: int
    end_line: int
    completed: bool


@dataclass
class FileMeta:
    """§10.2 report header inputs."""

    file_path: str
    tool: str = ""
    tool_version: str | None = None
    analyzed_at: datetime | None = None
    stages_detected: list[str] = field(default_factory=list)
    stages_completed: list[str] = field(default_factory=list)
    stages_missing_completion: list[str] = field(default_factory=list)
    total_lines: int = 0


# --- the protocols the layer codes against --------------------------------

class EpisodicMemory(ABC):
    """Events / templates / enrichments / stages (§14 "Episodic memory")."""

    @abstractmethod
    def get_event(self, event_id: int) -> Event | None: ...

    @abstractmethod
    def get_template(self, template_id: int) -> Template | None: ...

    @abstractmethod
    def get_enrichment(self, template_id: int) -> Enrichment | None: ...

    @abstractmethod
    def stage_at_line(self, line_no: int) -> str | None: ...

    @abstractmethod
    def events_in_window(self, start_line: int,
                         end_line: int) -> list[Event]: ...

    @abstractmethod
    def last_events(self, n: int) -> list[Event]:
        """§4.4 missing-completion: the last ``n`` events of the file."""

    @abstractmethod
    def stage_summary(self, stage: str) -> StageSummary: ...

    @abstractmethod
    def templates_in_stage(self, stage: str) -> list[Template]: ...

    @abstractmethod
    def file_meta(self) -> FileMeta: ...

    @abstractmethod
    def total_lines(self) -> int:
        """§7.1: validate a ``needs_more_context.around_line`` request."""

    @abstractmethod
    def message_ids_present(self) -> set[str]:
        """§9.1.1: is a message id the hypothesis mentions actually in the
        log (so it's worth a follow-up)?"""


class KnowledgeBase(ABC):
    """Semantic memory (§14). Read-only from this layer — it never writes
    the KB (KB management is its own command surface, §14)."""

    @abstractmethod
    def lookup(self, message_id: str) -> KBEntry | None: ...

    @abstractmethod
    def lookup_by_category(self, category: str, limit: int) -> list[KBEntry]:
        ...

    @abstractmethod
    def lookup_by_stage(self, stage: str, limit: int) -> list[KBEntry]: ...

    @abstractmethod
    def exists(self, ref_id: str) -> bool:
        """§8.2: is this a real KB id, or a hallucinated reference?"""

    @abstractmethod
    def known_message_ids(self) -> set[str]:
        """§9.1.4: does the KB cover this message id at all?"""

    @abstractmethod
    def is_empty(self) -> bool:
        """§12: an empty KB zeroes all KB-based scoring; the report says so."""


# --- in-memory reference implementations ----------------------------------

class InMemoryEpisodicMemory(EpisodicMemory):
    """Built straight from the upstream products. ``events`` is the parsed
    stream (already clustered, so ``template_id`` is populated); ``templates``
    the catalog; ``enrichments`` the per-template records. Stage spans are
    derived from the events unless explicit ``stages`` are supplied."""

    def __init__(self, events: list[Event], templates: list[Template],
                 enrichments: list[Enrichment] | None = None, *,
                 file_path: str = "<memory>", tool: str = "",
                 tool_version: str | None = None,
                 analyzed_at: datetime | None = None,
                 stages: list[StageInfo] | None = None) -> None:
        # Index by line_no (the id convention). Events may be multi-line; the
        # key is line_no (== line_span[0], a parser invariant).
        self._by_line: dict[int, Event] = {}
        self._lines: list[int] = []
        for ev in events:
            self._by_line[ev.line_no] = ev
            self._lines.append(ev.line_no)
        self._lines.sort()
        self._ordered = [self._by_line[ln] for ln in self._lines]

        self._templates = {t.template_id: t for t in templates}
        self._enr = {e.template_id: e for e in (enrichments or [])}

        self._explicit_stages = {s.name: s for s in (stages or [])}
        self._file_path = file_path
        self._tool = tool or (events[0].tool if events else "")
        self._tool_version = tool_version or (
            next((e.tool_version for e in events if e.tool_version), None))
        self._analyzed_at = analyzed_at or datetime.now()
        self._total_lines = max(
            (ev.line_span[1] for ev in events), default=0)

    # --- lookups ---

    def get_event(self, event_id: int) -> Event | None:
        return self._by_line.get(event_id)

    def get_template(self, template_id: int) -> Template | None:
        return self._templates.get(template_id)

    def get_enrichment(self, template_id: int) -> Enrichment | None:
        return self._enr.get(template_id)

    def stage_at_line(self, line_no: int) -> str | None:
        for s in self._explicit_stages.values():
            if s.start_line <= line_no <= s.end_line:
                return s.name
        ev = self._by_line.get(line_no)
        if ev is not None:
            return ev.stage
        # Nearest preceding event's stage — the active stage at that point.
        i = bisect.bisect_right(self._lines, line_no) - 1
        if i >= 0:
            return self._ordered[i].stage
        return None

    def events_in_window(self, start_line: int,
                         end_line: int) -> list[Event]:
        lo = bisect.bisect_left(self._lines, start_line)
        hi = bisect.bisect_right(self._lines, end_line)
        return self._ordered[lo:hi]

    def last_events(self, n: int) -> list[Event]:
        return self._ordered[-n:] if n > 0 else []

    def _stage_events(self, stage: str) -> list[Event]:
        if stage in (UNKNOWN_STAGE, NO_STAGE):
            want = {None, NO_STAGE} if stage == UNKNOWN_STAGE else {NO_STAGE}
            return [e for e in self._ordered if e.stage in want]
        s = self._explicit_stages.get(stage)
        if s is not None:
            return self.events_in_window(s.start_line, s.end_line)
        return [e for e in self._ordered if e.stage == stage]

    def stage_summary(self, stage: str) -> StageSummary:
        evs = self._stage_events(stage)
        summ = StageSummary(stage=stage, event_count=len(evs))
        sev: dict[str, int] = {}
        tids: set[int] = set()
        for e in evs:
            sev[e.severity.value] = sev.get(e.severity.value, 0) + 1
            if e.template_id is not None:
                tids.add(e.template_id)
            if summ.first_warning is None and e.severity in _WARN_PLUS:
                summ.first_warning = e
        summ.severity_counts = sev
        summ.template_count = len(tids)
        if evs:
            summ.start_line = evs[0].line_no
            summ.end_line = evs[-1].line_span[1]
        s = self._explicit_stages.get(stage)
        if s is not None:
            summ.start_line, summ.end_line = s.start_line, s.end_line
            summ.completed = s.completed
        return summ

    def templates_in_stage(self, stage: str) -> list[Template]:
        if stage in (UNKNOWN_STAGE, NO_STAGE):
            key = NO_STAGE
        else:
            key = stage
        out = [t for t in self._templates.values()
               if key in t.stage_distribution]
        out.sort(key=lambda t: t.template_id)
        return out

    def file_meta(self) -> FileMeta:
        detected: list[str] = []
        for e in self._ordered:
            if e.stage and e.stage not in detected:
                detected.append(e.stage)
        for name in self._explicit_stages:
            if name not in detected:
                detected.append(name)
        completed = [s.name for s in self._explicit_stages.values()
                     if s.completed]
        missing = [s.name for s in self._explicit_stages.values()
                   if not s.completed]
        return FileMeta(
            file_path=self._file_path, tool=self._tool,
            tool_version=self._tool_version, analyzed_at=self._analyzed_at,
            stages_detected=detected, stages_completed=completed,
            stages_missing_completion=missing,
            total_lines=self._total_lines)

    def total_lines(self) -> int:
        return self._total_lines

    def message_ids_present(self) -> set[str]:
        ids: set[str] = set()
        for ev in self._ordered:
            if ev.message_id:
                ids.add(ev.message_id)
        for t in self._templates.values():
            ids.update(t.message_id_distribution)
        return ids

    # --- causal-seeder reads (drop-in parity with ``EpisodicDAO``) -----
    # Not on the ``EpisodicMemory`` ABC: these mirror the DAO's §7 seed
    # surface so ``orchestration.seeding.Seeder`` is unit-testable with no
    # DB. Each matches its SQLite sibling's ordering exactly so the seeder
    # is backing-agnostic.

    def all_templates(self) -> list[Template]:
        return [self._templates[k] for k in sorted(self._templates)]

    def top_error_templates(self, n: int) -> list[Template]:
        errs = [t for t in self._templates.values() if t.is_error_template]
        errs.sort(key=lambda t: (-t.event_count, t.template_id))
        return errs[:max(0, n)]

    def stages_missing_completion(self) -> list[StageInfo]:
        # Truthiness is the only contract the seeder relies on (it emits a
        # bare MISSING_COMPLETION target); the DAO returns storage ``Stage``,
        # this returns the explicit ``StageInfo`` — both empty when nothing
        # is known, matching ``file_meta``'s own missing-stage logic.
        return [s for s in self._explicit_stages.values()
                if not s.completed]

    def first_severe_event_per_stage(self) -> list[Event]:
        first: dict = {}                       # stage key -> first severe ev
        for e in self._ordered:                # already line_no-ordered
            if e.severity in _WARN_PLUS and e.stage not in first:
                first[e.stage] = e
        order = sorted(first,
                       key=lambda k: (k is None, first[k].line_no))
        return [first[k] for k in order]


class InMemoryKnowledgeBase(KnowledgeBase):
    """A list of ``KBEntry`` indexed for the three §4.2 step-3 lookups. An
    empty KB is a first-class state (§12): every lookup returns nothing and
    ``is_empty`` is True so the layer/report can note reduced confidence."""

    def __init__(self, entries: list[KBEntry] | None = None) -> None:
        self._entries = list(entries or [])
        self._by_msg: dict[str, KBEntry] = {}
        self._by_id: dict[str, KBEntry] = {}
        for e in self._entries:
            self._by_id[e.ref_id] = e
            if e.message_id:
                self._by_msg[e.message_id] = e

    def lookup(self, message_id: str) -> KBEntry | None:
        return self._by_msg.get(message_id) or self._by_id.get(message_id)

    def lookup_by_category(self, category: str,
                           limit: int) -> list[KBEntry]:
        hits = [e for e in self._entries if e.category == category]
        return hits[:max(0, limit)]

    def lookup_by_stage(self, stage: str, limit: int) -> list[KBEntry]:
        hits = [e for e in self._entries if e.stage == stage]
        return hits[:max(0, limit)]

    def exists(self, ref_id: str) -> bool:
        return ref_id in self._by_id or ref_id in self._by_msg

    def known_message_ids(self) -> set[str]:
        return set(self._by_msg)

    def is_empty(self) -> bool:
        return not self._entries


def episodic_from_enrichments(
        events: list[Event], templates: list[Template],
        enrichments: list[Enrichment], **meta) -> InMemoryEpisodicMemory:
    """Convenience: only OK/CACHED enrichments carry semantic fields (§3 of
    enrichment_design); FAILED/SKIPPED are kept too so ``get_enrichment``
    still answers "we looked, here's the state" rather than ``None``."""
    keep = [e for e in enrichments
            if e.status in (EnrichmentStatus.OK, EnrichmentStatus.CACHED,
                            EnrichmentStatus.FAILED, EnrichmentStatus.SKIPPED)]
    return InMemoryEpisodicMemory(events, templates, keep, **meta)
