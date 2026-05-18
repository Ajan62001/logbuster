"""Deterministic causal-graph synthesis — resolves §15.3 of the design.

The Analysis layer produces flat, independent ``Finding`` records. §15.3
("how do we handle multi-finding cause chains? … keep flat") deferred the
"which finding is *the* root cause vs a downstream symptom" question. This
module answers it **deterministically, with no LLM** (design principle 7:
"the report is generated, not authored"), from signals already on the frozen
``Finding`` — nothing here is persisted and no schema field is added.

A DAG of cause→effect edges is built in reliability tiers:

* **tier 1 — strong:** the §9 follow-up tree (``triggered_by_finding_id``).
* **tier 2 — structural:** earlier-stage failure precedes a later one;
  an earlier root-cause-kind finding in the same stage; the *single
  strongest* severe precursor precedes a ``MISSING_COMPLETION`` (which is
  *never* a cause — terminal). A missing-completion is the shared *effect*
  of every prior failure, not a bridge between them: attaching it to one
  best precursor (not all of them) keeps genuinely independent root errors
  independent instead of false-merging them into a single chain whose
  "root" is then an arbitrary id tiebreak.
* **tier 3 — weak temporal:** same-stage earliest-precedes, used only to
  attribute an otherwise-orphan symptom; never lets a strictly-less-severe
  finding be crowned the cause of a more-severe one; hedged in wording.

Every edge is oriented cause→effect by one strict temporal total order
``_torder`` = (stage index, line position, finding id). Because every
retained edge increases strictly in ``_torder``, the graph is acyclic *by
construction* — that is the proof, not a runtime cycle check. Display
ordering / tie-breaks use ``order_key`` (the §10.3 report key, single-sourced
here so the renderer and this module can never drift).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from typing import Mapping

from .schema import Finding, FindingKind

# §10.3 ordering key part 1 — the single source (report.py imports this).
SEV_RANK = {"FATAL": 0, "ERROR": 1, "WARN": 2, "NOTE": 3,
            "INFO": 4, "DEBUG": 5, "UNKNOWN": 6}

_SEVERE = {"FATAL", "ERROR"}
_ROOTY_KINDS = {FindingKind.ERROR_CASCADE, FindingKind.FATAL_EVENT}
_FAR = 2 ** 62


def order_key(f: Finding, stage_order: dict[str, int]) -> tuple:
    """§10.3: severity, then stage order, then finding_id (zero-padded ⇒
    lexical == insertion order). The report's display/tie-break key."""
    return (SEV_RANK.get(f.severity, 99),
            stage_order.get(f.stage, len(stage_order)),
            f.finding_id)


def _pos(f: Finding) -> int:
    """Earliest concrete line this finding touches; large fallback so a
    finding with no positional evidence sorts last but stays deterministic
    (the finding_id tiebreak in ``_torder`` keeps it total)."""
    cands: list[int] = []
    if f.line_range:
        cands.append(f.line_range[0])
    if f.evidence_event_lines:
        cands.append(min(f.evidence_event_lines))
    return min(cands) if cands else _FAR


def _torder(f: Finding, stage_order: dict[str, int]) -> tuple:
    """The strict *causal* total order: stage, then line position, then id.
    Temporal precedence drives causation (not severity) — an upstream
    trigger precedes the downstream storm it caused."""
    return (stage_order.get(f.stage, len(stage_order)),
            _pos(f), f.finding_id)


def _root_key(f: Finding, stage_order: dict[str, int]) -> tuple:
    """Which of several candidates is *the* root cause. Severity first (a
    WARN must never outrank an ERROR), then — and this is the fix — temporal
    precedence (``_pos``) before the ``finding_id`` tiebreak. ``order_key``'s
    final discriminator is the bare id (discovery order); using it to crown a
    root meant the genuinely upstream error lost to whichever equally-severe
    finding merely got a lower number. ``_root_key`` instead honours the
    module's own stated principle — "an upstream trigger precedes the
    downstream storm" — so the earliest severe finding wins."""
    return (SEV_RANK.get(f.severity, 99),
            stage_order.get(f.stage, len(stage_order)),
            _pos(f), f.finding_id)


@dataclass(frozen=True)
class CausalEdge:
    src_finding_id: str                       # cause (earlier in _torder)
    dst_finding_id: str                       # effect
    tier: int                                 # 1 strong | 2 structural | 3 weak
    reason: str


@dataclass(frozen=True)
class CausalNode:
    finding_id: str                           # canonical id
    member_finding_ids: tuple[str, ...]       # canonical + absorbed dups
    role: str                                 # root | symptom | independent
    root_finding_id: str | None               # the root it is attributed to


@dataclass(frozen=True)
class CausalChain:
    root_finding_id: str
    ordered_finding_ids: tuple[str, ...]      # root → … → deepest leaf
    member_finding_ids: tuple[str, ...]       # whole component, order_key sort
    symptom_count: int
    weak: bool                                # any tier-3 edge in component


@dataclass(frozen=True)
class CausalGraph:
    nodes: tuple[CausalNode, ...] = ()
    edges: tuple[CausalEdge, ...] = ()
    chains: tuple[CausalChain, ...] = ()
    backref: Mapping[str, str] = field(default_factory=dict)      # fid -> root
    duplicate_of: Mapping[str, str] = field(default_factory=dict)  # dup -> canon


def chain_summary(graph: CausalGraph) -> tuple[int, int, int]:
    """``(findings_in_chains, chain_count, independent_count)`` — the §15.3
    report counts, single-sourced here so the Summary bullet and the Root
    Cause Summary header can never disagree if the definition changes."""
    n_chains = len(graph.chains)
    in_chains = sum(c.symptom_count for c in graph.chains) + n_chains
    n_indep = sum(1 for n in graph.nodes if n.role == "independent")
    return in_chains, n_chains, n_indep


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if (a or b) else 0.0


def _same_incident(a: Finding, b: Finding) -> bool:
    """Conservative dedupe predicate (Pass 0). A single shared signal is
    *not* enough — that would false-merge distinct findings.

    The cited ``evidence_event_lines`` are each finding's *subject* and the
    trustworthy signal: when both sides have them, their Jaccard alone
    decides — substantially disjoint evidence ⇒ genuinely different
    incidents, even if other fields look alike.

    ``related_template_ids`` is §4.2 *context*, not subject: a noisy log
    attaches the same handful of high-volume templates (a repeated mask
    error, an EMS-27 cap, …) to *every* finding's context, so a shared —
    even mostly-overlapping — related-template set is a false "same
    incident" signal. It is therefore only a fallback, used when at least
    one side has no evidence lines, and even then it needs a *strong*
    Jaccard, never a lone shared id. Mis-merging here is the bug that let a
    benign mask warning absorb the real IMPIMEX-4022 integrity error and be
    crowned the root cause."""
    ea, eb = set(a.evidence_event_lines), set(b.evidence_event_lines)
    if ea and eb:
        return _jaccard(ea, eb) >= 0.5      # decisive: distinct lines ⇒ distinct
    if a.stage == b.stage and a.kind == b.kind:
        ta, tb = set(a.related_template_ids), set(b.related_template_ids)
        if ta and tb and _jaccard(ta, tb) >= 0.5:
            return True
    return False


def build_causal_graph(findings: list[Finding],
                        stage_order: dict[str, int]) -> CausalGraph:
    """Pure, deterministic, total. Input order does not affect the result
    (everything is processed in ``order_key`` / ``_torder`` order)."""
    if not findings:
        return CausalGraph()

    ok = sorted(findings, key=lambda f: order_key(f, stage_order))
    by_id = {f.finding_id: f for f in ok}

    # --- Pass 0: dedupe near-duplicates (union-find; canon = min key) ---
    parent = {f.finding_id: f.finding_id for f in ok}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: str, y: str) -> None:
        rx, ry = find(x), find(y)
        if rx == ry:
            return
        # canonical = the smaller order_key of the two roots.
        keep, drop = sorted(
            (rx, ry), key=lambda i: order_key(by_id[i], stage_order))
        parent[drop] = keep

    for a, b in combinations(ok, 2):           # ok is sorted ⇒ stable
        if _same_incident(a, b):
            union(a.finding_id, b.finding_id)

    canon = {f.finding_id: find(f.finding_id) for f in ok}
    duplicate_of = {fid: c for fid, c in canon.items() if fid != c}
    members: dict[str, list[str]] = {}
    for fid in (f.finding_id for f in ok):
        members.setdefault(canon[fid], []).append(fid)

    reps = [by_id[c] for c in sorted(
        members, key=lambda c: order_key(by_id[c], stage_order))]
    rep_ids = {r.finding_id for r in reps}

    edges: dict[tuple, tuple] = {}             # (src,dst) -> (tier, reason)

    def add(a_fid: str, b_fid: str, tier: int, reason: str) -> None:
        ca, cb = canon.get(a_fid), canon.get(b_fid)
        if ca is None or cb is None or ca == cb:
            return
        fa, fb = by_id[ca], by_id[cb]
        ta, tb = _torder(fa, stage_order), _torder(fb, stage_order)
        src, dst = (ca, cb) if ta < tb else (cb, ca)   # orient cause→effect
        cur = edges.get((src, dst))
        if cur is None or tier < cur[0]:
            edges[(src, dst)] = (tier, reason)

    # --- Pass 1: STRONG — the §9 follow-up tree ---
    for f in ok:
        p = f.triggered_by_finding_id
        if p and p in by_id:
            add(p, f.finding_id, 1, "follow-up link")

    # --- Pass 2: STRUCTURAL — stage/kind temporal precedence ---
    # A MISSING_COMPLETION is the shared *effect* of every prior failure;
    # wiring all of them to it would merge unrelated root errors into one
    # component and crown an arbitrary one. It is handled separately below,
    # attached to its single strongest severe precursor only.
    reps_t = sorted(reps, key=lambda f: _torder(f, stage_order))
    for u, v in combinations(reps_t, 2):       # u strictly before v in _torder
        if (u.kind is FindingKind.MISSING_COMPLETION
                or v.kind is FindingKind.MISSING_COMPLETION):
            continue                            # never a cause / handled below
        su = stage_order.get(u.stage, len(stage_order))
        sv = stage_order.get(v.stage, len(stage_order))
        if su < sv and u.severity in _SEVERE and v.severity in _SEVERE:
            add(u.finding_id, v.finding_id, 2,
                "earlier-stage failure precedes")
        elif (su == sv and _pos(u) < _pos(v) and u.kind in _ROOTY_KINDS
              and u.severity in _SEVERE):
            add(u.finding_id, v.finding_id, 2,
                "earlier root-cause finding in stage")

    # --- Pass 2b: each MISSING_COMPLETION ⇒ its ONE best severe precursor.
    # "Best" = _root_key (severity, stage, line position, id): the most
    # severe, earliest real failure is the one to blame for the silence.
    # Independent severe errors that merely also preceded it stay independent.
    for mc in reps_t:
        if mc.kind is not FindingKind.MISSING_COMPLETION:
            continue
        mc_t = _torder(mc, stage_order)
        precursors = [
            f for f in reps_t
            if f.kind is not FindingKind.MISSING_COMPLETION
            and f.severity in _SEVERE
            and _torder(f, stage_order) < mc_t]
        if precursors:
            best = min(precursors,
                       key=lambda f: _root_key(f, stage_order))
            add(best.finding_id, mc.finding_id, 2,
                "precedes missing completion")

    # --- Pass 3: WEAK TEMPORAL — attribute *otherwise-orphan* symptoms ---
    # "Otherwise-orphan" is load-bearing: proximity is the last resort, used
    # only when no real (tier ≤ 2) structure explains the pair. A finding
    # already in a structural/strong edge has hard meaning — hanging
    # unrelated same-stage findings off it (or demoting it to a weak child)
    # by mere line proximity is exactly the false-chain this module exists
    # to prevent. Such nodes are skipped here; genuinely structure-free
    # neighbours (the two-lonely-warnings case) still link, hedged.
    incoming = {dst for (_s, dst) in edges}
    structural = {n for (s, d), (t, _r) in edges.items() if t <= 2
                  for n in (s, d)}
    by_stage: dict[object, list[Finding]] = {}
    for f in sorted(reps, key=lambda f: _torder(f, stage_order)):
        by_stage.setdefault(f.stage, []).append(f)
    for group in by_stage.values():
        head = group[0]
        if head.finding_id in structural:
            continue                              # already structurally anchored
        for later in group[1:]:
            # A weak temporal guess must not invert severity: a WARN that
            # merely appears earlier is not the "cause" of a later ERROR.
            cause_weaker = (SEV_RANK.get(head.severity, 99)
                            > SEV_RANK.get(later.severity, 99))
            if (later.finding_id not in incoming
                    and later.finding_id not in structural
                    and head.finding_id != later.finding_id
                    and not cause_weaker
                    and _pos(head) < _pos(later)):     # real line evidence
                add(head.finding_id, later.finding_id, 3,
                    "temporal proximity")

    # --- Pass 4 (proof/backstop): every edge strictly forward in _torder ---
    edge_list = [
        CausalEdge(s, d, t, r)
        for (s, d), (t, r) in edges.items()
        if _torder(by_id[s], stage_order) < _torder(by_id[d], stage_order)
    ]
    edge_list.sort(key=lambda e: (_torder(by_id[e.src_finding_id],
                                          stage_order),
                                  _torder(by_id[e.dst_finding_id],
                                          stage_order)))

    indeg = {r: 0 for r in rep_ids}
    out_adj: dict[str, list[str]] = {r: [] for r in rep_ids}
    undirected: dict[str, set] = {r: set() for r in rep_ids}
    for e in edge_list:
        indeg[e.dst_finding_id] += 1
        out_adj[e.src_finding_id].append(e.dst_finding_id)
        undirected[e.src_finding_id].add(e.dst_finding_id)
        undirected[e.dst_finding_id].add(e.src_finding_id)
    tier3_in: dict[str, bool] = {}
    for e in edge_list:
        if e.tier == 3:
            tier3_in[e.src_finding_id] = True
            tier3_in[e.dst_finding_id] = True

    # --- connected components (deterministic BFS in order_key order) ---
    seen: set = set()
    comps: list[list[str]] = []
    for r in sorted(rep_ids,
                    key=lambda i: order_key(by_id[i], stage_order)):
        if r in seen:
            continue
        comp, frontier = [], [r]
        seen.add(r)
        while frontier:
            n = frontier.pop(0)
            comp.append(n)
            for m in sorted(undirected[n],
                            key=lambda i: order_key(by_id[i], stage_order)):
                if m not in seen:
                    seen.add(m)
                    frontier.append(m)
        comps.append(comp)

    def longest_path(start: str) -> tuple[str, ...]:
        memo: dict[str, tuple[str, ...]] = {}

        def walk(n: str) -> tuple[str, ...]:
            if n in memo:
                return memo[n]
            best: tuple[str, ...] = ()
            for c in sorted(out_adj[n],
                            key=lambda i: order_key(by_id[i], stage_order)):
                p = walk(c)
                if (len(p) > len(best)
                        or (len(p) == len(best) and p and best
                            and order_key(by_id[p[0]], stage_order)
                            < order_key(by_id[best[0]], stage_order))):
                    best = p
            memo[n] = (n,) + best
            return memo[n]

        return walk(start)

    backref: dict[str, str] = {}
    chains: list[CausalChain] = []
    role: dict[str, str] = {}
    attributed_root: dict[str, str | None] = {}

    for comp in comps:
        comp_edges = any(
            e.src_finding_id in comp for e in edge_list
            if e.src_finding_id in comp and e.dst_finding_id in comp)
        if len(comp) == 1 and not comp_edges:
            n = comp[0]
            role[n] = "independent"
            attributed_root[n] = None
            continue
        sources = [n for n in comp if indeg[n] == 0]
        root = min(
            sources or comp,
            key=lambda i: _root_key(by_id[i], stage_order))
        weak = any(
            tier3_in.get(n, False) for n in comp)
        for n in comp:
            role[n] = "root" if n == root else "symptom"
            attributed_root[n] = None if n == root else root
            if n != root:
                for mfid in members[n]:
                    backref[mfid] = root
        comp_members = [
            m for n in sorted(
                comp, key=lambda i: order_key(by_id[i], stage_order))
            for m in members[n]]
        symptom_ct = len(comp_members) - len(members[root])
        chains.append(CausalChain(
            root_finding_id=root,
            ordered_finding_ids=longest_path(root),
            member_finding_ids=tuple(comp_members),
            symptom_count=symptom_ct,
            weak=weak))

    chains.sort(key=lambda c: order_key(by_id[c.root_finding_id],
                                        stage_order))

    nodes = tuple(
        CausalNode(
            finding_id=r,
            member_finding_ids=tuple(sorted(
                members[r],
                key=lambda i: order_key(by_id[i], stage_order))),
            role=role.get(r, "independent"),
            root_finding_id=attributed_root.get(r))
        for r in sorted(rep_ids,
                        key=lambda i: order_key(by_id[i], stage_order)))

    return CausalGraph(
        nodes=nodes, edges=tuple(edge_list), chains=tuple(chains),
        backref=backref, duplicate_of=duplicate_of)
