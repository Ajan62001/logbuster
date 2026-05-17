"""The Analysis layer — §1, §7, §8, §9, §12 of analysis_design.md.

Orchestrates one investigation target into one trustworthy ``Finding``:
context (§4) → LLM call → §8 validation with the §8.4 failure budget →
optional ONE §7 follow-up retrieval → computed §6 confidence → §9 follow-up
targets. "The highest-stakes LLM interaction in the system" — so every
fallible step is wrapped by a non-fallible frame (design principle 2).

Cross-layer reuse: the LLM transport is enrichment's ``LLMClient`` /
``OllamaClient`` / error types. They are generic transport (the enrichment
doc just happened to define them first); the analysis ``LLMConfig`` is
attribute-compatible, so nothing is duplicated. The "fake the engine"
testing stance carries over: inject a ``CallableLLMClient`` and an
``InMemory*`` DAO and the whole layer runs with no model and no database.

§8.4 / §12 policy lives here (one place), exactly as enrichment keeps its
degradation tree in its layer:

* invalid JSON / schema violation → ONE reformat retry, then target FAILED.
* quality-gate failure → REJECTED, no retry ("doesn't fix with retry").
* LLM timeout → target FAILED, logged.
* LLM unreachable → the whole layer halts gracefully; ``halted`` is set and
  every later ``analyze`` short-circuits to FAILED so a broken endpoint is
  not hammered (the same §10 stance enrichment takes).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..enrichment.llm import (LLMClient, LLMError, LLMTimeout,
                              LLMUnreachable, OllamaClient)
from .confidence import (apply_backing_cap, clamp_to_ceiling,
                         explain_confidence)
from .config import AnalysisConfig
from .context import (build_context, estimate_tokens,
                      with_additional_context)
from .debug import DebugTrace, LLMCall
from .followups import generate_followups
from .memory import EpisodicMemory, FileMeta, KnowledgeBase
from .prompt import PROMPT_VERSION, STRICT_PREFIX
from .report import ReportStats, render_report
from .schema import (Alternative, Confidence, Finding, FindingStatus, Target,
                     validate_finding)
from .validation import validate_response


@dataclass
class AnalysisResult:
    """Per-target outcome. ``status`` is always set — a result is a state,
    never a silent absence (the §3 discipline, shared with enrichment)."""

    status: FindingStatus
    target: Target
    finding: Finding | None = None
    followups: list[Target] = field(default_factory=list)
    reason: str = ""


class AnalysisLayer:
    def __init__(self, mem: EpisodicMemory, kb: KnowledgeBase,
                 config: AnalysisConfig | None = None,
                 client: LLMClient | None = None) -> None:
        self.mem = mem
        self.kb = kb
        self.config = config or AnalysisConfig()
        self._client = client                  # lazily built (Ollama)
        self.audit: list[str] = []

        # Run-scoped state.
        self.halted = False                    # §8.4 unreachable → stop
        self.llm_calls = 0
        self.debug = DebugTrace()              # filled iff config.debug
        self._dbg = None                       # current target's record
        self._seq = 0
        self._ids: set[str] = set()            # §12 id-collision guard
        self._seen_hypotheses: set[str] = set()  # §8.3 dup detection
        self._investigated_msg_ids: set[str] = set()
        self._conf_by_id: dict[str, Confidence] = {}  # §9.2 ceiling lookup

    # --- public entry points ------------------------------------------

    def analyze(self, target: Target) -> AnalysisResult:
        """Investigate one target → exactly one ``AnalysisResult`` (§1).

        With ``config.debug`` set, every step records into ``self.debug``;
        the ``finally`` guarantees the per-target record's final status is
        stamped no matter which exit path is taken."""
        rec = self.debug.new(repr(target)) if self.config.debug else None
        self._dbg = rec
        try:
            res = self._analyze(target, rec)
            if rec is not None:
                rec.status = res.status.value
                rec.finding_id = (res.finding.finding_id
                                  if res.finding else None)
                rec.result_reason = res.reason
                rec.followups = [repr(t) for t in res.followups]
            return res
        finally:
            self._dbg = None

    def _analyze(self, target: Target, rec) -> AnalysisResult:
        cfg = self.config
        if not cfg.enabled:
            return self._fail(target, "analysis-disabled")
        if self.halted:                        # §8.4 last row
            return self._fail(target, "service unavailable (layer halted)")
        if target.message_id:
            self._investigated_msg_ids.add(target.message_id)

        # §4.2 step 1: no primary evidence → reject the target.
        built = build_context(target, self.mem, self.kb, cfg)
        if built.rejected:
            if rec is not None:
                rec.rejected = built.rejected
            self.audit.append(f"analyze {target.kind.value}: rejected "
                              f"({built.rejected})")
            return self._fail(target, built.rejected)
        if rec is not None:
            rec.stage, rec.severity = built.stage, built.severity
            rec.line_range = built.line_range
            rec.kb_match, rec.msg_id_known = built.kb_match, built.msg_id_known
            rec.kb_empty = built.kb_empty
            rec.provided_lines = sorted(built.provided_lines)
            rec.related_event_ids = built.related_event_ids
            rec.related_template_ids = built.related_template_ids
            rec.prompt_tokens_est = (estimate_tokens(built.system)
                                     + estimate_tokens(built.user))

        try:
            vr = self._call_and_validate(built, allow_followup=True,
                                         label="primary")
        except LLMUnreachable as ex:           # §8.4: halt the whole layer
            self.halted = True
            self.audit.append(
                f"analyze: service unavailable ({ex}); layer halted, "
                f"partial results returned")
            return self._fail(target, f"service unavailable: {ex}")
        except LLMTimeout as ex:               # §8.4: this target FAILED
            self.audit.append(f"analyze {target.kind.value}: timeout ({ex})")
            return self._fail(target, f"llm-timeout: {ex}")

        # §7: at most ONE additional-context round, gated by config.
        if (vr.outcome == "ok" and vr.fields.get("needs_more_context")
                and cfg.enable_followup_retrieval):
            built2 = self._maybe_followup_retrieval(target, built, vr)
            if built2 is not None:
                try:
                    # §7.1 step 4: the second response must not ask for more.
                    vr = self._call_and_validate(built2,
                                                 allow_followup=False,
                                                 label="followup")
                except LLMUnreachable as ex:
                    self.halted = True
                    return self._fail(target, f"service unavailable: {ex}")
                except LLMTimeout as ex:
                    return self._fail(target, f"llm-timeout: {ex}")
                built = built2

        if rec is not None:
            rec.validation_outcome = vr.outcome
            rec.validation_reason = vr.reason
            rec.strip_notes = list(vr.notes)

        if vr.outcome == "quality_fail":       # §8.3: REJECTED, no retry
            self.audit.append(f"analyze {target.kind.value}: rejected "
                              f"({vr.reason})")
            return AnalysisResult(FindingStatus.REJECTED, target,
                                  reason=vr.reason)
        if vr.outcome != "ok":                 # parse/schema retry exhausted
            self.audit.append(f"analyze {target.kind.value}: failed "
                              f"({vr.reason})")
            return self._fail(target, vr.reason)

        for n in vr.notes:                     # §8.2 strip audit
            self.audit.append(f"analyze {target.kind.value}: {n}")

        finding = self._build_finding(target, built, vr)
        validate_finding(finding)              # §8.1 tripwire, never silent
        self._conf_by_id[finding.finding_id] = finding.confidence
        if cfg.quality.reject_duplicate_hypotheses:
            self._seen_hypotheses.add(vr.fields["_norm_hypothesis"])

        followups = generate_followups(
            finding, target, self.mem, self.kb, cfg,
            self._investigated_msg_ids)
        self.audit.append(
            f"analyze {target.kind.value}: ok {finding.finding_id} "
            f"conf={finding.confidence.value} "
            f"followups={len(followups)}")
        return AnalysisResult(FindingStatus.OK, target, finding,
                              followups, "ok")

    def analyze_all(self, seeds: list[Target]) -> list[AnalysisResult]:
        """Convenience driver: a depth-bounded queue (§9.3 already caps the
        tree at 2). The real agent loop owns global queue de-dup (§9.2);
        this is the self-contained equivalent the report renderer consumes.
        Stops feeding the moment the layer halts (§8.4)."""
        results: list[AnalysisResult] = []
        queue = list(seeds)
        while queue:
            if self.halted:
                for t in queue:
                    results.append(self._fail(t, "layer halted"))
                break
            res = self.analyze(queue.pop(0))
            results.append(res)
            queue.extend(res.followups)        # §9.3 bounds the depth
        return results

    def report(self, results: list[AnalysisResult],
               stats: ReportStats | None = None,
               meta: FileMeta | None = None) -> str:
        """Render `report.md` from OK results (§10). De-emphasises non-OK
        outcomes into the §10.2 'not investigated' count via ``stats``."""
        meta = meta or self.mem.file_meta()
        findings = [r.finding for r in results
                    if r.status is FindingStatus.OK and r.finding]
        stats = stats or ReportStats()
        if not stats.skipped_targets:
            stats.skipped_targets = sum(
                1 for r in results if r.status is not FindingStatus.OK)
        if self.kb.is_empty() and "knowledge base is empty" not in \
                " ".join(stats.notes):
            stats.notes.append(
                "knowledge base is empty — confidence scoring reduced (§12)")
        if not meta.stages_detected:
            stats.notes.append(
                "stage detection produced no stages for this log (§12)")
        if not stats.llm_calls:
            stats.llm_calls = self.llm_calls
        return render_report(findings, meta, stats)

    # --- §8.4 call + bounded reformat retry ----------------------------

    def _call_and_validate(self, built, allow_followup: bool,
                           label: str = "primary"):
        """One LLM call; on parse/schema failure, ONE corrective retry
        (§8.4). Quality failures are returned as-is (no retry)."""
        cfg = self.config
        attempts = 0
        prefix = ""
        while True:
            raw = self._complete(built.system, prefix + built.user,
                                 label if attempts == 0 else "reformat-retry")
            vr = validate_response(raw, built, self.kb, cfg,
                                   self._seen_hypotheses)
            if not allow_followup and vr.outcome == "ok":
                vr.fields["needs_more_context"] = None  # §7.1 step 4 cap
            if vr.outcome in ("ok", "quality_fail"):
                return vr
            if attempts >= cfg.max_format_retries:
                return vr                       # exhausted → caller fails it
            attempts += 1
            # §8.4: the retry "mentions the specific violation".
            prefix = (STRICT_PREFIX + f"(previous problem: {vr.reason})\n\n")
            self.audit.append(
                f"analyze: {vr.outcome} ({vr.reason}) -> reformat retry")

    def _maybe_followup_retrieval(self, target, built, vr):
        """§7.1: validate the request, then build the second context. An
        invalid request is ignored and the first response stands (§7.1.4 /
        §12 'bad line')."""
        nmc = vr.fields["needs_more_context"]
        line = nmc["around_line"]
        if not (1 <= line <= max(1, built.total_lines)):
            self.audit.append(
                f"analyze {target.kind.value}: ignored needs_more_context "
                f"(line {line} out of 1..{built.total_lines})")
            vr.fields["needs_more_context"] = None
            return None
        self.audit.append(                      # §7.3 audit the retrieval
            f"analyze {target.kind.value}: followup retrieval line {line} "
            f"reason={nmc['reason']!r}")
        return with_additional_context(
            built, line, nmc["reason"], self.mem, self.config)

    # --- helpers -------------------------------------------------------

    def _complete(self, system: str, user: str,
                  label: str = "primary") -> str:
        client = self._ensure_client()
        self.llm_calls += 1
        raw = ""
        try:
            raw = client.complete(system, user)
            return raw
        except (LLMUnreachable, LLMTimeout) as ex:
            raw = f"<{type(ex).__name__}: {ex}>"
            raise
        except LLMError as ex:                  # bad envelope → empty (§8.4)
            self.audit.append(f"analyze: llm error {ex!r} -> empty response")
            raw = f"<LLMError: {ex!r}>"
            return ""
        finally:
            # Single capture point for *every* round-trip (primary, the
            # §8.4 reformat retry, the §7 second call) — including the ones
            # that raised, so a halt/timeout is visible in the trace too.
            if self._dbg is not None:
                self._dbg.llm_calls.append(LLMCall(
                    n=len(self._dbg.llm_calls) + 1, label=label,
                    system=system, user=user, raw=raw))

    def _ensure_client(self) -> LLMClient:
        if self._client is None:
            self._client = OllamaClient(self.config.llm)
        return self._client

    def _new_finding_id(self) -> str:
        """Sequential, zero-padded (§10.3 lexical == insertion order), with
        the §12 collision retry."""
        while True:
            self._seq += 1
            fid = f"F-{self._seq:03d}"
            exists = getattr(self, "id_exists", None)
            if fid in self._ids or (exists and exists(fid)):
                continue
            self._ids.add(fid)
            return fid

    def _build_finding(self, target: Target, built, vr) -> Finding:
        f = vr.fields
        ev_n = len(f["evidence_event_lines"])
        cc = self.config.confidence
        # Audit C3: None when no primary event resolved the signal (so it is
        # omitted from the breakdown, not scored 0).
        ppc = built.primary_parser_conf
        parser_ok = None if ppc is None else ppc > cc.parser_confidence_min
        conf, breakdown = explain_confidence(
            f["self_confidence"], built.kb_match, ev_n,
            built.msg_id_known, cc, primary_parser_conf_ok=parser_ok)
        # §6.2 backing cap (audit R4), before the §9.2 ceiling.
        capped = apply_backing_cap(conf, built.kb_match, built.msg_id_known,
                                   cc)
        backing_capped = capped is not conf
        conf = capped
        ceiling_repr = None
        # §9.2: a follow-up inherits its parent's confidence as a ceiling.
        if (target.triggered_by_finding_id
                and self.config.followups.inherit_confidence_ceiling):
            parent = self._conf_by_id.get(
                target.triggered_by_finding_id, Confidence.UNKNOWN)
            clamped = clamp_to_ceiling(conf, parent)
            if clamped is not conf:
                ceiling_repr = parent.value
            conf = clamped
        if self._dbg is not None:
            self._dbg.confidence_inputs = {
                "self": f["self_confidence"], "kb_match": built.kb_match,
                "evidence_count": ev_n, "msg_id_known": built.msg_id_known,
                "primary_parser_conf": ppc}
            self._dbg.confidence_breakdown = breakdown
            self._dbg.confidence_final = conf.value
            self._dbg.confidence_ceiling = ceiling_repr
            self._dbg.confidence_backing_cap = backing_capped
        return Finding(
            finding_id=self._new_finding_id(),
            kind=target.kind,
            prompt_version=self.config.prompt_version or PROMPT_VERSION,
            model_name=self.config.llm.model_name,
            created_at=datetime.now(),
            triggered_by_finding_id=target.triggered_by_finding_id,
            title=f["title"], summary=f["summary"],
            hypothesis=f["hypothesis"],
            suggested_actions=f["suggested_actions"],
            alternatives=[Alternative(h, r) for h, r in f["alternatives"]],
            confidence=conf, self_confidence=f["self_confidence"],
            kb_references=f["kb_references"],
            evidence_event_lines=f["evidence_event_lines"],
            related_event_ids=built.related_event_ids,
            related_template_ids=built.related_template_ids,
            stage=built.stage, severity=built.severity,
            line_range=built.line_range,
            used_followup_retrieval=built.user.count(
                "[ADDITIONAL CONTEXT REQUESTED]") > 0)

    def _fail(self, target: Target, reason: str) -> AnalysisResult:
        return AnalysisResult(FindingStatus.FAILED, target, reason=reason)
