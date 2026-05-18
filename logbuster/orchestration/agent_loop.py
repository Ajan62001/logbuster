"""The agent loop — the spine that turns the per-target investigation
*primitive* (``AnalysisLayer.analyze``) into actual root-cause analysis.

``analysis_design.md`` §1/§9 deliberately defer three things to "the agent
loop": deciding *what* to investigate (the :mod:`.seeding` Seeder), global
queue de-duplication of follow-ups (§9.2 — ``followups.py`` only drops
self-duplicates and says so), and budget. This module owns the second and
third; it is extracted from the inline loop ``Pipeline._analyze`` carried so
it is unit-testable with no DB and no model (the codebase's "fake the engine"
stance), while the pipeline keeps ownership of *effects* (store / audit /
commit) via the ``on_*`` callbacks.

Placed in ``orchestration`` (not ``analysis``) on purpose: it integrates the
finding cache, the ``pending_targets`` continue contract and ``session_id``,
all orchestration concerns. ``AnalysisLayer.analyze_all`` stays the
analysis-only self-contained driver the report path / analysis tests use.

No SQL here (§2 principle 2): the finding cache is duck-typed, effects are
callbacks.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

from ..analysis import AnalysisResult, FindingStatus
from .seeding import target_identity


@dataclass
class LoopOutcome:
    """What the loop did. ``remaining`` is the live queue tail *in order* —
    the pipeline persists it via ``save_pending_targets`` so ``continue``
    replays exactly the work a budget-exhausted/halted run skipped."""

    results: list[AnalysisResult] = field(default_factory=list)
    findings_ok: int = 0
    cache_hits: int = 0
    remaining: list = field(default_factory=list)
    halted: bool = False
    stopped_reason: str = ""          # "" | "budget" | "wall_clock" | "halted"


class AgentLoop:
    """Drives seeds → findings under global dedup + budget.

    Behaviour-equivalent to the loop it replaces (so every existing
    orchestration test stays green): budget is checked *before* the pop;
    only an OK finding (fresh or cache-served) consumes the budget; a cache
    hit stores + counts but spawns no follow-ups. The *new* behaviour —
    global de-duplication of seeds and follow-ups against both the
    investigated set and the live queue — only ever removes redundant work,
    never adds or reorders it.
    """

    def __init__(self, layer, *, finding_cache=None, prompt_hash_fn,
                 prompt_version: str = "", on_cache_hit=None,
                 on_finding_ok=None, max_findings: int = 0,
                 wall_clock_budget_s: float = 0.0,
                 clock=time.monotonic, force: bool = False) -> None:
        self.layer = layer
        self.finding_cache = finding_cache       # duck-typed ProceduralDAO
        self.prompt_hash_fn = prompt_hash_fn     # Target -> str
        self.prompt_version = prompt_version
        self.on_cache_hit = on_cache_hit         # (target, prompt_hash)
        self.on_finding_ok = on_finding_ok       # (finding, target, hash)
        self.max_findings = max_findings         # 0 ⇒ unbounded
        self.wall_clock_budget_s = wall_clock_budget_s   # 0.0 ⇒ unbounded
        self.clock = clock
        self.force = force

    def run(self, seeds: list) -> LoopOutcome:
        layer = self.layer
        queue: deque = deque()
        seen: set = set()                        # investigated / cache-served
        queued: set = set()                      # currently in the queue
        out = LoopOutcome()
        t0 = self.clock() if self.wall_clock_budget_s else 0.0

        # Seeds in the seeder's priority order, deduped (stable).
        for s in seeds:
            k = target_identity(s)
            if k in queued:
                continue
            queue.append(s)
            queued.add(k)

        while queue:
            if layer.halted:                     # §8.4 — LLM died mid-run
                out.stopped_reason = "halted"
                break
            if self.max_findings and out.findings_ok >= self.max_findings:
                out.stopped_reason = "budget"
                break
            if (self.wall_clock_budget_s
                    and (self.clock() - t0) >= self.wall_clock_budget_s):
                out.stopped_reason = "wall_clock"
                break

            target = queue.popleft()
            k = target_identity(target)
            queued.discard(k)
            if k in seen:                        # already done via another path
                continue
            seen.add(k)

            ph = self.prompt_hash_fn(target)

            # G2: finding cache, per target, *before* building the prompt.
            if self.finding_cache is not None:
                cached = self.finding_cache.get_finding_cache(
                    ph, self.prompt_version, self.force)
                if cached is not None:
                    if self.on_cache_hit:
                        self.on_cache_hit(target, ph)
                    out.cache_hits += 1
                    out.results.append(
                        AnalysisResult(FindingStatus.OK, target, cached))
                    if self.on_finding_ok:
                        self.on_finding_ok(cached, target, ph)
                    out.findings_ok += 1
                    continue                     # cache hit ⇒ no follow-ups

            res = layer.analyze(target)
            out.results.append(res)
            if res.status is FindingStatus.OK and res.finding is not None:
                if self.finding_cache is not None:
                    self.finding_cache.put_finding_cache(ph, res.finding)
                if self.on_finding_ok:
                    self.on_finding_ok(res.finding, target, ph)
                out.findings_ok += 1
                for f in res.followups:          # §9.3 already caps depth at 2
                    fk = target_identity(f)
                    if fk in seen or fk in queued:
                        continue
                    queue.append(f)
                    queued.add(fk)

        out.remaining = list(queue)
        out.halted = layer.halted
        return out
