"""Memory access seam — §5, §14 of retrieval_design.md.

Exactly the stance ``analysis/memory.py`` takes: the layer codes against
*protocols* with in-memory reference implementations assembled from the
frozen upstream products (``Event`` / ``Template`` / ``Enrichment``), so the
whole retrieval suite runs with **no database and no model**. A real
Storage-layer DAO is a drop-in — it already satisfies the read shape
(``EpisodicDAO`` carries the keyword/structured surface; ``SemanticDAO``
carries ``lookup_message_id`` whose ``KBMessageID.provisional`` is exactly
what §8.1 needs). The retrieval layer only ever round-trips opaque ids.

Reference-impl id convention is the Analysis one: an event's id *is* its
1-indexed ``line_no`` (§10 stores these for follow-up resolution; the report
and §8.3 render ``<line>:``). The keyword/structured methods are the §5
signals' only contact with episodic memory — the *actual* indexed matching
(LIKE / FTS over event bodies, template strings, enrichment descriptions)
belongs to the Storage DAO when one is wired; the in-memory impl does the
equivalent in Python so the layer is testable without it. No persistence
text lives in this package (the §2-principle-2 "one door" rule).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from math import log1p

from ..analysis.memory import FileMeta
from ..clustering.template import NO_STAGE, Template
from ..enrichment.schema import Enrichment, EnrichmentStatus
from ..schema import Event, Severity
from .schema import Candidate

# Severity floor ordering (§4 ``severity_floor`` / §5.3). UNKNOWN is the
# parser sentinel — it never satisfies a floor.
_SEV_RANK = {
    Severity.FATAL.value: 5, Severity.ERROR.value: 4, Severity.WARN.value: 3,
    Severity.NOTE.value: 2, Severity.INFO.value: 1, Severity.DEBUG.value: 0,
    Severity.UNKNOWN.value: -1,
}


def severity_meets(value: str, floor: str) -> bool:
    """True when ``value`` is at or above ``floor`` (§5.3 structured filter
    and §9 honest-gap severity ranking share this single ordering)."""
    return _SEV_RANK.get(value, -1) >= _SEV_RANK.get(floor, 99)


def _dominant_severity(t: Template) -> str:
    sd = t.severity_distribution
    return max(sd, key=sd.get) if sd else Severity.UNKNOWN.value


# --- KB seam (carries the §8.1 provisional flag the Analysis KBEntry lacks)

@dataclass
class RetrievedKBEntry:
    """One KB hit with the provenance §8.1 requires. ``provisional`` is the
    locked-decision discriminator — provisional entries are attached and
    marked but contribute **zero** to any expressed confidence (KB §4.2)."""

    ref_id: str
    text: str
    provisional: bool = False
    message_id: str | None = None


class RetrievalKB(ABC):
    """Semantic memory, read-only (§8.1). A Storage ``SemanticDAO`` is a
    drop-in via :func:`kb_from_semantic_dao`; an absent/empty KB is a
    first-class state (§6.4 / §13), never an error."""

    @abstractmethod
    def lookup(self, message_id: str) -> RetrievedKBEntry | None: ...

    @abstractmethod
    def is_empty(self) -> bool: ...


class InMemoryRetrievalKB(RetrievalKB):
    """Reference KB: a list of entries indexed by message id. Empty by
    default (KB management is its own command surface, §14)."""

    def __init__(self, entries: list[RetrievedKBEntry] | None = None) -> None:
        self._by_msg: dict[str, RetrievedKBEntry] = {}
        for e in entries or []:
            if e.message_id:
                self._by_msg[e.message_id] = e
            self._by_msg.setdefault(e.ref_id, e)

    def lookup(self, message_id: str) -> RetrievedKBEntry | None:
        return self._by_msg.get(message_id)

    def is_empty(self) -> bool:
        return not self._by_msg


def kb_from_semantic_dao(dao) -> RetrievalKB:
    """Adapt a Storage ``SemanticDAO`` (or anything with
    ``lookup_message_id``/``is_empty``) into a :class:`RetrievalKB`, surfacing
    the ``provisional`` flag §8.1 needs. Kept here so the drop-in claim is
    real and tested without retrieval importing storage at module load."""

    class _Adapter(RetrievalKB):
        def lookup(self, message_id: str) -> RetrievedKBEntry | None:
            m = dao.lookup_message_id(message_id)
            if m is None:
                return None
            parts = [m.meaning.strip()]
            if m.common_causes:
                parts.append("Common causes: " + "; ".join(m.common_causes))
            if m.typical_fix:
                parts.append("Typical fix: " + m.typical_fix.strip())
            return RetrievedKBEntry(
                ref_id=m.message_id, text="\n".join(parts),
                provisional=bool(m.provisional), message_id=m.message_id)

        def is_empty(self) -> bool:
            return dao.is_empty()

    return _Adapter()


# --- audit seam (matches EpisodicDAO.audit exactly → DAO is a drop-in) -----

class AuditSink(ABC):
    """The §12 chat-mode audit trail. The signature mirrors
    ``EpisodicDAO.audit`` so the real DAO is a drop-in; best-effort, an
    audit-write failure must never abort the retrieval it only observes."""

    @abstractmethod
    def audit(self, event_type: str, payload: dict,
              session_id: str | None = None) -> None: ...


class ListAuditSink(AuditSink):
    """Reference sink: keep rows in a list (the no-DB test path, the same
    role ``AnalysisLayer.audit`` plays)."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, dict, str | None]] = []

    def audit(self, event_type: str, payload: dict,
              session_id: str | None = None) -> None:
        try:
            self.rows.append((event_type, dict(payload), session_id))
        except Exception:
            pass

    def types(self) -> list[str]:
        return [t for t, _, _ in self.rows]


# --- episodic seam --------------------------------------------------------

class RetrievalMemory(ABC):
    """The episodic surface the §5 signals + §8 assembly read. A Storage
    ``EpisodicDAO`` satisfies this shape; the in-memory impl backs the
    suite."""

    @abstractmethod
    def all_templates(self) -> list[Template]: ...

    @abstractmethod
    def get_template(self, template_id: int) -> Template | None: ...

    @abstractmethod
    def get_event(self, line_no: int) -> Event | None: ...

    @abstractmethod
    def get_enrichment(self, template_id: int) -> Enrichment | None: ...

    @abstractmethod
    def keyword_candidates(self, keywords: list[str],
                           limit: int) -> list[Candidate]:
        """§5.1: lexical match over event bodies / template strings /
        enrichment descriptions, ranked by match density × event_count."""

    @abstractmethod
    def structured_candidates(self, *, stage: str | None,
                              severity_floor: str | None,
                              message_id: str | None,
                              time_hint: str | None,
                              limit: int) -> list[Candidate]:
        """§5.3: pure-metadata filter, ranked by severity then count."""

    @abstractmethod
    def representative_events(self, template_id: int,
                              n: int) -> list[Event]:
        """§8.3 step 3: 1-2 raw event lines for the top-N candidates."""

    @abstractmethod
    def top_severity_templates(self, n: int) -> list[Template]:
        """§9 honest-gap note: 'the highest-severity issues found were …'."""

    @abstractmethod
    def file_meta(self) -> FileMeta: ...

    @abstractmethod
    def total_lines(self) -> int: ...

    @abstractmethod
    def message_ids_present(self) -> set[str]: ...


def _candidate_from_template(t: Template, enr: Enrichment | None) -> Candidate:
    md = t.message_id_distribution
    mid = max(md, key=md.get) if md else None
    sd = t.stage_distribution
    stage = next((k for k in sd if k != NO_STAGE), None)
    desc = (enr.description if enr is not None
            and enr.status in (EnrichmentStatus.OK, EnrichmentStatus.CACHED)
            and enr.description else None)
    text = t.template_str + ((" — " + desc) if desc else "")
    return Candidate(
        kind="template", template_id=t.template_id, text=text,
        severity=_dominant_severity(t), count=t.event_count,
        message_id=mid, stage=stage, description=desc)


def _candidate_from_event(e: Event) -> Candidate:
    return Candidate(
        kind="event", event_line=e.line_no, text=e.body,
        severity=e.severity.value, count=1, message_id=e.message_id,
        stage=e.stage)


class InMemoryRetrievalMemory(RetrievalMemory):
    """Built straight from the upstream products — the same constructor
    shape as ``InMemoryEpisodicMemory``. Stage/severity/keyword matching is
    done in Python (the Storage DAO does the indexed equivalent)."""

    def __init__(self, events: list[Event], templates: list[Template],
                 enrichments: list[Enrichment] | None = None, *,
                 file_path: str = "<memory>", tool: str = "") -> None:
        self._events = sorted(events, key=lambda e: e.line_no)
        self._by_line = {e.line_no: e for e in self._events}
        self._templates = {t.template_id: t for t in templates}
        self._enr = {e.template_id: e for e in (enrichments or [])}
        self._file_path = file_path
        self._tool = tool or (events[0].tool if events else "")
        self._total = max((e.line_span[1] for e in events), default=0)

    # --- direct lookups ---

    def all_templates(self) -> list[Template]:
        return [self._templates[k] for k in sorted(self._templates)]

    def get_template(self, template_id: int) -> Template | None:
        return self._templates.get(template_id)

    def get_event(self, line_no: int) -> Event | None:
        return self._by_line.get(line_no)

    def get_enrichment(self, template_id: int) -> Enrichment | None:
        return self._enr.get(template_id)

    # --- §5.1 keyword ---

    def keyword_candidates(self, keywords: list[str],
                           limit: int) -> list[Candidate]:
        terms = [k.lower() for k in keywords if k.strip()]
        if not terms:
            return []
        scored: list[tuple[float, int, Candidate]] = []
        for t in self.all_templates():
            enr = self._enr.get(t.template_id)
            hay = (t.template_str + " " + (
                enr.description if enr is not None and enr.description
                else "")).lower()
            hits = sum(1 for term in terms if term in hay)
            if hits == 0:
                continue
            # Match density × event_count (§5.1): a hit on a 45k-occurrence
            # template outranks a one-off. log-damp the count so a single
            # giant template can't drown a precise rarer match entirely.
            density = hits / len(terms)
            score = density * (1.0 + log1p(t.event_count))
            scored.append((score, t.template_id,
                           _candidate_from_template(t, enr)))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [c for _, _, c in scored[:max(0, limit)]]

    # --- §5.3 structured ---

    def structured_candidates(self, *, stage, severity_floor, message_id,
                              time_hint, limit) -> list[Candidate]:
        # An instance-specific message_id question resolves to events (§15.1).
        if message_id:
            evs = [e for e in self._events if e.message_id == message_id]
            if severity_floor:
                evs = [e for e in evs
                       if severity_meets(e.severity.value, severity_floor)]
            evs = self._apply_time(evs, time_hint)
            return [_candidate_from_event(e) for e in evs[:max(0, limit)]]
        # Otherwise template-level metadata filter.
        if stage is None and severity_floor is None and time_hint is None:
            return []
        out: list[Template] = []
        for t in self.all_templates():
            if stage is not None and stage not in t.stage_distribution:
                continue
            if severity_floor is not None and not severity_meets(
                    _dominant_severity(t), severity_floor):
                continue
            out.append(t)
        # Rank by severity then count (§5.3); time_hint biases by first_line.
        out.sort(key=lambda t: (-_SEV_RANK.get(_dominant_severity(t), -1),
                                -t.event_count, t.template_id))
        if time_hint in ("start", "first", "before"):
            out.sort(key=lambda t: t.first_line)
        elif time_hint in ("end", "last", "after"):
            out.sort(key=lambda t: -t.last_line)
        return [_candidate_from_template(t, self._enr.get(t.template_id))
                for t in out[:max(0, limit)]]

    def _apply_time(self, evs: list[Event], hint: str | None) -> list[Event]:
        if hint in ("end", "last", "after"):
            return list(reversed(evs))
        return evs

    # --- §8 / §9 support ---

    def representative_events(self, template_id: int,
                              n: int) -> list[Event]:
        if n <= 0:
            return []
        out = [e for e in self._events if e.template_id == template_id]
        return out[:n]

    def top_severity_templates(self, n: int) -> list[Template]:
        ts = sorted(
            self.all_templates(),
            key=lambda t: (-_SEV_RANK.get(_dominant_severity(t), -1),
                           -t.event_count, t.template_id))
        return ts[:max(0, n)]

    def file_meta(self) -> FileMeta:
        detected: list[str] = []
        for e in self._events:
            if e.stage and e.stage not in detected:
                detected.append(e.stage)
        return FileMeta(file_path=self._file_path, tool=self._tool,
                        stages_detected=detected, total_lines=self._total)

    def total_lines(self) -> int:
        return self._total

    def message_ids_present(self) -> set[str]:
        ids = {e.message_id for e in self._events if e.message_id}
        for t in self._templates.values():
            ids.update(t.message_id_distribution)
        return ids
