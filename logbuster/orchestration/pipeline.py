"""The pipeline contract + preflight — §4, §5.2, §7.1, §7.5.

The system-level statement of Storage G1: the strictly sequential
``preflight → parse → cluster → enrich → vector → analyze → render`` pipeline,
each storage phase fully committing before the next, crash-resume driven by
``meta.last_phase_completed``. Three reconciliations with the shipped, frozen
layers are made explicit (see the package docstring); the load-bearing ones
are restated at their sites below.

**DECISION — phase mapping (§4 vs the frozen Storage contract).** Storage's
``PHASES`` commits four: ``parse/cluster/enrich/analyze``. ``preflight`` is
phase 0 (no DB yet — exactly the §4 table). ``vector`` and ``render`` are
*not* separately committed: the design itself states ``vector`` is
rebuildable and skippable ("Skipped ≠ completed", §4) and ``render`` only
writes a file and re-hashes (§7.5). Both are therefore idempotent post-steps
of ``enrich`` / ``analyze`` — a resume re-runs them harmlessly rather than
needing a fifth/sixth committed boundary. This keeps the frozen Storage
schema untouched while honouring the §4 logical order. Overridable: give them
their own ``last_phase_completed`` values if true mid-phase resume of a
multi-GB ``.vec`` build is ever needed (a v2 streaming concern, §11).

**DECISION — seeding & stages.** Deciding *what* to investigate is the
(unwritten) agent loop's job (§12). The pipeline reuses the same explicit
stand-in seeder the shipped ``__main__`` documents, but reads it from the
DAO's §7 agent-seed surface so it works identically on a fresh run and on a
resumed/continued one. No shipped layer produces ``Stage`` rollups, so v1
leaves ``stages`` empty and the analysis layer reads stage context from the
``events.stage`` column via ``EpisodicDAO``'s documented fallback.

**DECISION — priority_score stand-in.** Storage's ``store_finding`` requires
the agent-doc R2 ``priority_score`` (a number). The agent doc is unwritten;
:func:`_standin_priority` is a deterministic kind+confidence placeholder,
the same honest-stand-in stance the seeder takes — never a guess dressed as
the real ranker.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field

from ..analysis import (AnalysisLayer, AnalysisResult, FindingKind,
                        FindingStatus, ReportStats, SchemaError, Target)
from ..clustering import ClusteringLayer
from ..driver import FileParser
from ..enrichment import EnrichmentStatus
from ..enrichment.layer import EnrichmentLayer
from ..retrieval import (HashingEmbedder, InMemoryRetrievalMemory,
                         build_vector_index, sidecar_path_for)
from ..storage import (EpisodicDAO, ProceduralDAO, SemanticDAO, StorageError,
                       build_knowledge_db)
from ..storage.episodic import sha256_file
from .config import LAYER_ANALYSIS, LAYER_ENRICHMENT, Config
from .llm import OrchestratedLLMClient, ping_model
from .oplog import OpLog

# Phase 0 (no DB) and the two idempotent post-steps — distinct from Storage's
# four committed PHASES (the documented phase-mapping DECISION above).
PHASE_PREFLIGHT = "preflight"
PHASE_VECTOR = "vector"
PHASE_RENDER = "render"

_KIND_WEIGHT = {
    FindingKind.FATAL_EVENT: 9, FindingKind.MISSING_COMPLETION: 8,
    FindingKind.ERROR_CASCADE: 8, FindingKind.REPEATED_ERROR: 6,
    FindingKind.FIRST_STAGE_WARNING: 5, FindingKind.GENERIC_ISSUE: 4,
}


class PreflightError(Exception):
    """Phase 0 failed — config/model/disk/schema/sha256. Raised so the run
    dies *before* the expensive parse (§4 / §2 principle 6). Distinct from
    ``StorageError`` (a mid-run DB fault): this one means "never started"."""


def target_prompt_hash(target: Target, prompt_version: str,
                       model: str) -> str:
    """§5.2 G2 key. The analyze phase consults the finding cache *per target,
    before building the prompt* — so the key is the target's identity plus
    the prompt/model pins (the cache also pins version+model internally; this
    makes the pre-prompt lookup possible without first constructing the
    prompt). Deterministic and stable within a ``prompt_version``."""
    kind = target.kind.value if isinstance(target.kind, FindingKind) \
        else str(target.kind)
    parts = (kind, target.primary_event_id, target.primary_template_id,
             target.stage, target.line_no, target.message_id,
             target.triggered_by_finding_id, prompt_version, model)
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:32]


def _standin_priority(finding) -> float:
    """Agent-doc R2 ``priority_score`` stand-in (see module docstring)."""
    return float(_KIND_WEIGHT.get(finding.kind, 4)
                 + finding.confidence.rank)


@dataclass
class PhaseOutcome:
    name: str
    status: str                                # ran|skipped|resumed|stopped
    detail: str = ""


@dataclass
class PipelineResult:
    """The run's machine-readable outcome. ``schema_version`` ties ``--json``
    stability to the DB schema (§7.3) — one versioning scheme, not two."""

    logfile: str
    schema_version: int
    phases: list[PhaseOutcome] = field(default_factory=list)
    parsed_events: int = 0
    templates: int = 0
    enriched: int = 0
    findings: int = 0
    finding_cache_hits: int = 0
    pending_targets: int = 0
    vector_built: bool = False
    report_path: str | None = None
    logfile_changed_midrun: bool = False
    halted: bool = False
    audit_tail: list[str] = field(default_factory=list)

    def to_json_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,   # §7.3 — assert on this
            "logfile": self.logfile,
            "phases": [{"phase": p.name, "status": p.status,
                        "detail": p.detail} for p in self.phases],
            "parsed_events": self.parsed_events,
            "templates": self.templates,
            "enriched": self.enriched,
            "findings": self.findings,
            "finding_cache_hits": self.finding_cache_hits,
            "pending_targets": self.pending_targets,
            "vector_built": self.vector_built,
            "report_path": self.report_path,
            "logfile_changed_midrun": self.logfile_changed_midrun,
            "halted": self.halted,
            "audit_tail": self.audit_tail[-40:],
        }


class Pipeline:
    """The composition root's runtime. Constructs every layer with injected
    config + DAOs + the §5 LLM client (DI, no globals — §2 principle 3) and
    drives the §4 phase table. The injection seams (``enrich_client`` /
    ``analysis_client`` / ``embedder``) mirror the rest of the codebase so
    the whole pipeline runs with no model and a deterministic embedder."""

    def __init__(self, logfile: str, config: Config, oplog: OpLog, *,
                 force: bool = False, no_vector: bool = False,
                 stop_after: str = "", continue_run: bool = False,
                 allow_no_llm: bool = False,
                 session_id: str | None = None,
                 enrich_client=None, analysis_client=None,
                 embedder=None, seed_targets=None) -> None:
        self.logfile = os.path.abspath(logfile)
        self.cfg = config
        self.log = oplog
        self.force = force
        self.no_vector = no_vector
        self.stop_after = stop_after or config.pipeline.stop_after
        self.continue_run = continue_run
        self.allow_no_llm = allow_no_llm
        self.session_id = session_id          # G3: NULL for batch, set in chat
        self._enrich_client = enrich_client
        self._analysis_client = analysis_client
        self._embedder = embedder or HashingEmbedder(
            config.retrieval.vector.fallback_dim)
        # The seed seam. ``None`` ⇒ the DAO-read stand-in seeder. The agent
        # loop (unwritten, §12) is the real producer of investigation
        # targets; this is its injection point — the same "fake the engine"
        # stance ``analysis.memory``'s DAO ABCs and ``CallableLLMClient``
        # take, so budget/continue behaviour is deterministically testable
        # without relying on a fixture happening to be error-rich.
        self._seed_override = list(seed_targets) if seed_targets else None

        self.dao: EpisodicDAO | None = None
        self.kb = None
        self.result = PipelineResult(self.logfile, config.schema_version)
        self._preflight_sha = ""
        # In-memory products carried between phases of a *single* full run
        # (the documented retention DECISION — shipped clustering is a
        # streaming transform, not a DB reader; true streaming is v2, §11).
        self._templates: list = []
        self._records: list = []

    # --- phase 0 ------------------------------------------------------

    def preflight(self) -> None:
        """§4 phase 0: verify config (already typed-validated at load),
        model availability, output writability, and DB schema/sha256 — any
        failure exits before phase 1 (principle 6)."""
        self.log.phase(PHASE_PREFLIGHT)
        cfg = self.cfg

        if not os.path.isfile(self.logfile):
            raise PreflightError(f"logfile not found: {self.logfile}")

        # Output writability: the report + the .vec sidecar sit next to the
        # log; the episodic DB dir is checked by the DAO. Fail here, not 50M
        # events in (principle 6 / Storage §12 row 1).
        out_dir = os.path.dirname(self.logfile) or "."
        if not os.access(out_dir, os.W_OK):
            raise PreflightError(
                f"output directory not writable: {out_dir}")

        # Model pings (§4 DECISION). Skipped for injected clients (tests /
        # the explicit offline path) and when the operator opts into the
        # graceful-degradation path the layers already implement (§5.3).
        self._preflight_models()

        # KB compile: best-effort wiring, not novel behaviour. If the source
        # tree exists and the compiled DB is absent, compile it so analysis
        # reads a current KB; any failure → empty KB, first-class (§12).
        self._maybe_compile_kb()

        # Open the episodic DB: this *is* the §4 schema/sha256 gate —
        # ``open_or_create`` refuses a sha256 collision without --force (G4)
        # and a newer schema (§8), and resumes from ``last_phase_completed``
        # (G1). Kept open for the whole run (one writer, WAL).
        try:
            self.dao = EpisodicDAO.open_or_create(
                self.logfile, self.cfg.storage, force=self.force)
        except StorageError as e:
            # A refusal is actionable, not a crash — surface it as the
            # phase-0 gate it is.
            raise PreflightError(str(e)) from e
        self._preflight_sha = self.dao.get_meta("logfile_sha256") or ""
        self.kb = SemanticDAO.open(self.cfg.storage)
        self.log.info("preflight ok: resume_phase=%s kb_empty=%s",
                      self.dao.resume_phase, self.kb.is_empty())

    def _preflight_models(self) -> None:
        cfg = self.cfg
        want_enrich = (self._enrich_client is None
                       and cfg.enrichment.enabled
                       and not cfg.enrichment.enrich_none)
        want_analysis = (self._analysis_client is None
                         and cfg.analysis.enabled)
        models: set[str] = set()
        if want_enrich:
            models.add(cfg.llm.model_for(LAYER_ENRICHMENT))
        if want_analysis:
            models.add(cfg.llm.model_for(LAYER_ANALYSIS))
        if not models:
            return
        for m in sorted(models):
            ok, detail = ping_model(cfg.llm.base_url, m,
                                    timeout_s=min(5.0, cfg.llm.request_timeout_s))
            if ok:
                self.log.info("preflight model %s: %s", m, detail)
            elif self.allow_no_llm:
                self.log.warn(
                    "preflight model %s unreachable (%s); --allow-no-llm "
                    "set — layers will degrade gracefully (§5.3)", m, detail)
            else:
                raise PreflightError(
                    f"model {m!r} preflight failed: {detail}. Fix it, or "
                    f"pass --allow-no-llm to run with graceful LLM "
                    f"degradation (§5.3).")

    def _maybe_compile_kb(self) -> None:
        src = os.path.abspath(os.path.expanduser(
            self.cfg.knowledge_base.source_dir))
        db = self.cfg.storage.knowledge_db
        if os.path.isdir(src) and not os.path.exists(db):
            try:
                summary = build_knowledge_db(src, db)
                self.log.info("compiled knowledge.db from %s (%s)",
                              src, summary)
            except (OSError, ValueError) as e:
                self.log.warn("knowledge.db compile failed (%r); "
                              "running with empty KB (§12)", e)

    # --- the driver ---------------------------------------------------

    def run(self) -> PipelineResult:
        """Drive the §4 phase table in order, skipping committed phases on
        resume. Returns a :class:`PipelineResult` regardless of whether the
        run drained the queue or persisted a remainder for ``continue``."""
        if self.dao is None:
            self.preflight()
        assert self.dao is not None
        dao = self.dao

        if self._stopped_after(PHASE_PREFLIGHT):
            return self._finish()

        # parse + cluster: one streaming pass (the retention DECISION).
        if dao.should_run("parse") or dao.should_run("cluster"):
            self._parse_and_cluster()
            if self._stopped_after("cluster"):
                return self._finish()
        else:
            self._mark("parse", "resumed", "already committed")
            self._mark("cluster", "resumed", "already committed")

        # enrich.
        if dao.should_run("enrich"):
            self._enrich()
            if self._stopped_after("enrich"):
                return self._finish()
        else:
            self._mark("enrich", "resumed", "already committed")

        # vector — idempotent post-step of enrich; only this run builds it
        # ("Orchestration owns the enrich-phase-end .vec build").
        self._vector()
        if self._stopped_after(PHASE_VECTOR):
            return self._finish()

        # analyze (+ §5.2 G2, §7.1 continue).
        if dao.should_run("analyze"):
            self._analyze()
            if self._stopped_after("analyze"):
                return self._finish()
        else:
            self._mark("analyze", "resumed", "already committed")

        # render — idempotent post-step of analyze; §7.5 mid-run re-hash.
        self._render()
        return self._finish()

    # --- phase 1+2: parse → cluster (single streaming pass) -----------

    def _parse_and_cluster(self) -> None:
        dao = self.dao
        self.log.phase("parse")
        fp = FileParser(self.logfile)
        clusterer = ClusteringLayer(self.cfg.clustering)
        stream = clusterer.process(fp.events())

        retained: list = []
        for ev in stream:                       # one pass, parser→clusterer
            retained.append(ev)
        n = dao.insert_events(retained)
        tool = retained[0].tool if retained else ""
        if tool:
            dao.set_meta("tool", tool)
        dao.mark_phase_completed("parse")       # builds deferred indexes
        self.result.parsed_events = n
        self._mark("parse", "ran", f"{n} events, tool={tool or '-'}")
        self.log.phase("parse", events=n, tool=tool or "-")

        self.log.phase("cluster")
        self._templates = clusterer.finalize()
        dao.upsert_templates(self._templates)
        # Stages: no shipped layer owns the rollup (see module docstring);
        # EpisodicDAO falls back to the events.stage column, so analysis
        # still gets stage context. v1 leaves ``stages`` empty by decision.
        dao.mark_phase_completed("cluster")
        self.result.templates = len(self._templates)
        self._mark("cluster", "ran", f"{len(self._templates)} templates")
        for a in clusterer.audit:
            self.log.debug("cluster: %s", a)
        self.log.phase("cluster", templates=len(self._templates))

    # --- phase 3: enrich ----------------------------------------------

    def _enrich(self) -> None:
        dao = self.dao
        cfg = self.cfg
        self.log.phase("enrich")
        if not self._templates:                 # resumed past cluster
            self._templates = self._load_templates_from_dao()
        client = self._enrich_client or OrchestratedLLMClient(
            cfg.llm, LAYER_ENRICHMENT, cfg.enrichment.llm, oplog=self.log)
        layer = EnrichmentLayer(cfg.enrichment, client)
        records = layer.enrich(self._templates)
        for r in records:
            dao.upsert_enrichment(r)
        dao.mark_phase_completed("enrich")
        self._records = records
        ok = sum(1 for r in records
                 if r.status in (EnrichmentStatus.OK, EnrichmentStatus.CACHED))
        self.result.enriched = ok
        self._mark("enrich", "ran",
                   f"{ok}/{len(records)} enriched")
        for a in layer.audit[-20:]:
            self.log.debug("enrich: %s", a)
        self.log.phase("enrich", enriched=ok, total=len(records))

    # --- phase 4: vector (idempotent post-step of enrich) -------------

    def _vector(self) -> None:
        if self.no_vector or not self.cfg.retrieval.vector.enabled:
            self._mark(PHASE_VECTOR, "skipped",
                       "--no-vector / disabled (chat degrades, Retrieval §6.4)")
            self.log.phase(PHASE_VECTOR, status="skipped")
            return
        if not self._templates:                 # resumed past enrich, no
            self._mark(PHASE_VECTOR, "skipped",  # in-memory products this run
                       "built by the run that did enrich")
            return
        try:
            mem = InMemoryRetrievalMemory(
                [], self._templates, self._records,
                file_path=self.logfile)
            idx = build_vector_index(mem, self._embedder)
            idx.save(sidecar_path_for(self.logfile, self.cfg.retrieval))
            self.result.vector_built = True
            self._mark(PHASE_VECTOR, "ran", f"{len(idx)} vectors")
            self.log.phase(PHASE_VECTOR, vectors=len(idx))
        except OSError as e:
            # The sidecar is an accelerator, never a source of truth
            # (Retrieval §6.3) — a failed build degrades chat, never the run.
            self._mark(PHASE_VECTOR, "skipped", f"build failed: {e!r}")
            self.log.warn("vector build failed (%r); chat will degrade", e)

    # --- phase 5: analyze (+ §5.2 G2, §7.1 continue) ------------------

    def _analyze(self) -> None:
        dao = self.dao
        cfg = self.cfg
        self.log.phase("analyze")
        client = self._analysis_client or OrchestratedLLMClient(
            cfg.llm, LAYER_ANALYSIS, cfg.analysis.llm, oplog=self.log)
        layer = AnalysisLayer(dao, self.kb, cfg.analysis, client)
        proc = ProceduralDAO(cfg.storage,
                              model_name=cfg.llm.model_for(LAYER_ANALYSIS))
        pv = cfg.analysis.prompt_version

        if self.continue_run:
            queue = dao.load_pending_targets(self.session_id)
            self.log.info("continue: %d pending target(s) reloaded",
                          len(queue))
        elif self._seed_override is not None:
            queue = list(self._seed_override)
            self.log.info("seeded %d target(s) (injected agent seam)",
                          len(queue))
        else:
            queue = self._seed_targets()
            self.log.info("seeded %d target(s) (agent-loop stand-in)",
                          len(queue))

        results: list[AnalysisResult] = []
        cap = cfg.budget.max_findings
        produced = 0
        while queue:
            if layer.halted:                    # §8.4 — LLM died mid-run
                break
            if cap and produced >= cap:         # §7.1 budget exhaustion
                break
            target = queue.pop(0)
            ph = target_prompt_hash(target, pv,
                                    cfg.llm.model_for(LAYER_ANALYSIS))
            # §5.2: the analyze phase checks the finding cache per target
            # *before building the prompt*. --force bypasses (§5.2).
            cached = proc.get_finding_cache(ph, pv, force=self.force)
            if cached is not None:
                dao.audit("finding_cache_hit",
                          {"prompt_hash": ph, "kind": target.kind.value},
                          self.session_id)
                self.result.finding_cache_hits += 1
                results.append(AnalysisResult(FindingStatus.OK, target,
                                              cached))
                self._store(dao, cached, target, ph)
                produced += 1
                continue
            res = layer.analyze(target)
            results.append(res)
            if res.status is FindingStatus.OK and res.finding is not None:
                proc.put_finding_cache(ph, res.finding)
                self._store(dao, res.finding, target, ph)
                produced += 1
                queue.extend(res.followups)     # §9.3 bounds the depth

        proc.close()
        # §7.1: a non-empty queue (budget exhausted *or* layer halted) is
        # persisted and analyze is left *uncommitted*, so `continue`/rerun
        # re-enters this phase and drains it. A drained queue commits the
        # phase and clears any prior remainder.
        self.result.findings = sum(
            1 for r in results if r.status is FindingStatus.OK)
        self.result.halted = layer.halted
        if queue or layer.halted:
            saved = dao.save_pending_targets(queue, self.session_id)
            self.result.pending_targets = saved
            self._mark("analyze", "stopped",
                       f"{self.result.findings} findings, {saved} pending "
                       f"({'halted' if layer.halted else 'budget'})")
            self.log.phase("analyze", findings=self.result.findings,
                           pending=saved,
                           halted=layer.halted)
        else:
            dao.clear_pending_targets(self.session_id)
            dao.mark_phase_completed("analyze")
            self._mark("analyze", "ran",
                       f"{self.result.findings} findings, "
                       f"{self.result.finding_cache_hits} cache hits")
            self.log.phase("analyze", findings=self.result.findings,
                           cache_hits=self.result.finding_cache_hits)
        self._results = results
        for a in layer.audit[-20:]:
            self.log.debug("analyze: %s", a)

    def _store(self, dao, finding, target: Target, ph: str) -> None:
        """Persist a finding through the DAO. A finding that cannot be
        anchored to evidence (§4.6 tripwire) is kept in the report but not
        stored — degrade, don't abort the run for one un-anchorable result
        (this is the analyze-phase boundary's call, not a storage fault)."""
        try:
            dao.store_finding(
                finding, priority_score=_standin_priority(finding),
                primary_event_id=target.primary_event_id,
                primary_template_id=target.primary_template_id,
                created_by="rca_pipeline", prompt_hash=ph,
                session_id=self.session_id)
        except SchemaError as e:
            self.log.warn("finding %s not persisted (%s)",
                          finding.finding_id, e)

    def _seed_targets(self) -> list[Target]:
        """Agent-loop stand-in (see module docstring), read from the DAO's
        §7 agent-seed surface so it is identical fresh or resumed."""
        dao = self.dao
        seeds: list[Target] = []
        n = self.cfg.budget.seed_targets_max
        for t in dao.top_error_templates(n):
            enr = dao.get_enrichment(t.template_id)
            if enr is not None and enr.confirmed_severity == "FATAL":
                seeds.append(Target(kind=FindingKind.FATAL_EVENT,
                                    primary_template_id=t.template_id))
            elif enr is not None and enr.is_root_cause_indicator:
                seeds.append(Target(kind=FindingKind.ERROR_CASCADE,
                                    primary_template_id=t.template_id,
                                    line_no=t.first_line))
            else:
                seeds.append(Target(kind=FindingKind.GENERIC_ISSUE,
                                    primary_template_id=t.template_id))
        seeds = seeds[:n]
        if dao.stages_missing_completion():
            seeds.insert(0, Target(kind=FindingKind.MISSING_COMPLETION))
        return seeds

    def _load_templates_from_dao(self) -> list:
        """Resume helper: the seeder reads templates from the DAO, but the
        enrich layer wants the catalog. ``top_error_templates`` with a large
        bound is the available DAO surface; a full ``all_templates`` is the
        agent doc's to add — this is the honest v1 slice (enrich on a resumed
        run re-enriches what the cache already covers, cheaply)."""
        return self.dao.all_templates()

    # --- phase 6: render (idempotent post-step; §7.5) -----------------

    def _render(self) -> None:
        dao = self.dao
        self.log.phase(PHASE_RENDER)
        results = getattr(self, "_results", [])
        layer = AnalysisLayer(dao, self.kb, self.cfg.analysis)
        stats = ReportStats(
            total_templates=self.result.templates or dao.count_templates(),
            templates_enriched=self.result.enriched,
            llm_calls=0)

        # §7.5: re-hash the file. If it changed since preflight, the run's
        # inputs were not immutable — warn loudly in the report (audit A2's
        # concrete home).
        changed = False
        try:
            now_sha = sha256_file(self.logfile)
            changed = bool(self._preflight_sha) and now_sha != self._preflight_sha
        except OSError:
            pass
        if changed:
            self.result.logfile_changed_midrun = True
            stats.notes.append(
                "logfile modified during analysis; results may be "
                "inconsistent — rerun with --force (§7.5 / audit A2)")
            self.log.warn("logfile changed mid-run (sha256 mismatch); "
                          "report carries the §7.5 warning")
            dao.audit("logfile_changed_midrun",
                      {"preflight": self._preflight_sha[:12],
                       "render": now_sha[:12]}, self.session_id)

        report_md = layer.report(results, stats)
        report_path = f"{self.logfile}.report.md"
        try:
            with open(report_path, "w", encoding="utf-8") as fh:
                fh.write(report_md)
            self.result.report_path = report_path
            self._mark(PHASE_RENDER, "ran", report_path)
            self.log.phase(PHASE_RENDER, path=report_path,
                           changed=changed)
        except OSError as e:
            # Render writes a file; a write fault here is not a DB fault.
            # Surface it but don't lose the analysis already committed.
            self._mark(PHASE_RENDER, "skipped", f"write failed: {e!r}")
            self.log.error("report write failed (%r)", e)

    # --- helpers ------------------------------------------------------

    def _mark(self, name: str, status: str, detail: str = "") -> None:
        self.result.phases.append(PhaseOutcome(name, status, detail))

    def _stopped_after(self, phase: str) -> bool:
        if self.stop_after and self.stop_after == phase:
            self._mark(phase, "stopped", "--stop-after")
            self.log.info("halting after %s (--stop-after)", phase)
            return True
        return False

    def _finish(self) -> PipelineResult:
        if self.dao is not None:
            try:
                self.result.audit_tail = self.dao.audit_tail(40)
            except StorageError:
                pass
            self.dao.close()
        return self.result
