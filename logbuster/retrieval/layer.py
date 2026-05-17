"""The Retrieval layer — §3, §10, §12, §13 of retrieval_design.md.

Turns a free-form chat question into a bounded, relevant ``RetrievedContext``
that provably fits the chat budget. The pipeline (§3) is fully deterministic
except Step 1's single optional intent call; nothing loops — the same
non-fallible-frame discipline analysis takes (design principle 2).

Steps:
  1 intent parse (heuristic-first; one optional bounded LLM call)
  2 follow-up resolution (seed from the prior turn's retrieved_ids)
  3 three signals (keyword / vector / structured, independent)
  4 weighted-RRF fusion (+ the §10 follow-up pseudo-signal)
  5 KB enrichment (verified + provisional, marked)
  6 budgeted assembly (specified §8.2 truncation order)
  7 audit (the §12 chat-mode trail, every row stamped with session_id)

Every §13 failure mode degrades quality, never crashes (the governing rule
of every prior layer): an intent-call failure falls back to the heuristic
parse; a missing/corrupt vector index drops to keyword+structured; all
signals empty is the §9 honest-emptiness context, not a failure; only the
storage/IO faults the DAO itself raises are fatal.
"""

from __future__ import annotations

from ..analysis.context import estimate_tokens
from ..enrichment.llm import LLMClient
from .assembly import assemble_context, input_budget
from .config import RetrievalConfig
from .prompt import build_system_prompt
from .fusion import fuse
from .intent import parse_intent
from .memory import (AuditSink, ListAuditSink, RetrievalKB, RetrievalMemory,
                     _candidate_from_event, _candidate_from_template)
from .schema import (Candidate, RetrievedContext, RetrievedIds,
                     StructuredIntent, validate_intent,
                     validate_retrieved_context)
from .signals import run_signals
from .vector import Embedder, VectorIndex, load_or_build

# §12 event vocabulary (reuses the audit vocabulary; the storage
# ``audit_log`` accepts any string, so this is the documented set, not a
# constraint). ``chat_answer`` is the Interaction layer's row but logged in
# the same session trail (§12) — retrieval emits the first six.
RETRIEVAL_AUDIT_EVENTS = (
    "chat_turn_received", "intent_parsed", "retrieval_signals",
    "retrieval_fused", "retrieval_empty", "context_assembled")


class RetrievalLayer:
    def __init__(self, mem: RetrievalMemory, kb: RetrievalKB,
                 config: RetrievalConfig | None = None, *,
                 embedder: Embedder | None = None,
                 intent_client: LLMClient | None = None,
                 audit_sink: AuditSink | None = None,
                 logfile_path: str | None = None) -> None:
        self.mem = mem
        self.kb = kb
        self.config = config or RetrievalConfig()
        self._embedder = embedder
        self._intent_client = intent_client
        self._sink = audit_sink or ListAuditSink()
        self._logfile_path = logfile_path
        self.audit: list[str] = []           # human-readable, no-DB parity

        # §6.3: the vector index is built once (load the sidecar if current,
        # else rebuild). None ⇒ the vector signal degrades to nothing (§6.4).
        self._index: VectorIndex | None = None
        self._index_ready = False

    # --- public entry point -------------------------------------------

    def retrieve(self, question: str, *, session_id: str | None = None,
                 history: list | None = None) -> RetrievedContext:
        """One chat turn → one ``RetrievedContext`` (§3). ``history`` is the
        Interaction layer's ``ConversationTurn`` list (Agent §2.5 shape);
        retrieval only reads the most recent turn's ``retrieved_ids`` for
        §10 follow-up seeding — it never owns history storage (§14)."""
        cfg = self.config
        history = history or []
        self._emit("chat_turn_received",
                   {"question": question}, session_id)

        # STEP 1 — INTENT.
        intent = parse_intent(question, self.mem, cfg, self._intent_client)
        # §10/§13: is_followup but no prior turn ⇒ clear, retrieve fresh.
        prior_ids = self._prior_retrieved_ids(history)
        if intent.is_followup and prior_ids is None:
            intent.is_followup = False
        validate_intent(intent)              # tripwire, never silent
        self._emit("intent_parsed",
                   {"llm_assisted": intent.llm_assisted,
                    "stage": intent.stage,
                    "severity_floor": intent.severity_floor,
                    "message_id": intent.message_id,
                    "keywords": intent.keywords,
                    "is_followup": intent.is_followup,
                    "unanswerable_from_log": intent.unanswerable_from_log},
                   session_id)
        self.audit.append(
            f"intent: {'llm' if intent.llm_assisted else 'heuristic'} "
            f"stage={intent.stage} sev={intent.severity_floor} "
            f"mid={intent.message_id} kw={len(intent.keywords)} "
            f"followup={intent.is_followup}")

        if not cfg.enabled:                  # master switch
            return self._disabled_context(question, intent, cfg)

        if intent.unanswerable_from_log:     # §4.3 short-circuit to §9
            ctx = assemble_context(question, intent, [], self.mem, self.kb,
                                   cfg, history)
            self._finish(ctx, session_id)
            return ctx

        # STEP 2 — FOLLOW-UP RESOLUTION (seed from prior retrieved_ids).
        seeds, followup_ranked = self._followup_seeds(intent, prior_ids)

        # STEP 3 — THREE SIGNALS.
        signals = run_signals(intent, self.mem, self._vector_index(),
                              self._embedder, cfg)
        if seeds:
            signals["_seed"] = seeds         # weight 0; enters fusion merged
        self._emit("retrieval_signals",
                   {k: len(v) for k, v in signals.items()}, session_id)
        self.audit.append(
            "signals: " + ", ".join(f"{k}={len(v)}"
                                    for k, v in signals.items()))

        # STEP 4 — FUSION + relevance floor (§7/§9/§10).
        fused = fuse(signals, cfg, followup_ranked)
        kept = [c for c in fused
                if c.fused_score >= cfg.relevance_floor
                or "followup" in c.signals]   # §10: prior items bypass floor
        kept = kept[:cfg.top_candidates_max]
        self._emit("retrieval_fused",
                   {"kept": len(kept), "considered": len(fused),
                    "top": [(c.key, round(c.fused_score, 5))
                            for c in kept[:10]]}, session_id)
        self.audit.append(
            f"fused: {len(kept)}/{len(fused)} above floor "
            f"{cfg.relevance_floor}")

        # STEPS 5-6 — KB ENRICHMENT + BUDGETED ASSEMBLY.
        ctx = assemble_context(question, intent, kept, self.mem, self.kb,
                               cfg, history)
        self._finish(ctx, session_id)
        return ctx

    # --- §10 conversational memory ------------------------------------

    @staticmethod
    def _prior_retrieved_ids(history: list) -> RetrievedIds | None:
        """The most recent turn that actually retrieved something — the §10
        anchor for "tell me more about that"."""
        for turn in reversed(history):
            rid = getattr(turn, "retrieved_ids", None)
            if rid is not None and not rid.is_empty():
                return rid
        return None

    def _followup_seeds(self, intent: StructuredIntent,
                        prior: RetrievedIds | None
                        ) -> tuple[list[Candidate], list[tuple]]:
        """§10: rehydrate the prior turn's ids into seed candidates and an
        ordered ``(key, prior_rank)`` list for the pseudo-signal. Only when
        this turn is a resolved follow-up."""
        if not intent.is_followup or prior is None:
            return [], []
        seeds: list[Candidate] = []
        ranked: list[tuple] = []
        rank = 0
        for tid in prior.template_ids:
            t = self.mem.get_template(tid)
            if t is None:
                continue
            rank += 1
            c = _candidate_from_template(t, self.mem.get_enrichment(tid))
            seeds.append(c)
            ranked.append((c.key, rank))
        for ln in prior.event_lines:
            e = self.mem.get_event(ln)
            if e is None:
                continue
            rank += 1
            c = _candidate_from_event(e)
            seeds.append(c)
            ranked.append((c.key, rank))
        return seeds, ranked

    # --- helpers -------------------------------------------------------

    def _vector_index(self) -> VectorIndex | None:
        if not self._index_ready:
            self._index = load_or_build(
                self.mem, self.config, self._embedder, self._logfile_path)
            self._index_ready = True
            if self._index is None:
                self.audit.append(
                    "vector: index unavailable — fusion on keyword+"
                    "structured (§6.4)")
        return self._index

    def _disabled_context(self, question, intent,
                           cfg) -> RetrievedContext:
        note = "(retrieval is disabled by configuration)"
        text = (f"[SYSTEM]\n{build_system_prompt()}\n\n"
                f"[QUESTION]\n{question.strip()}\n\n[NOTE]\n{note}")
        return RetrievedContext(
            text=text, intent=intent, empty=True, gap_note=note,
            token_estimate=estimate_tokens(text))

    def _finish(self, ctx: RetrievedContext,
                session_id: str | None) -> None:
        if ctx.empty:
            self._emit("retrieval_empty",
                       {"gap_note": ctx.gap_note}, session_id)
            self.audit.append("retrieval: honest-emptiness path (§9)")
        self._emit("context_assembled",
                   {"tokens": ctx.token_estimate,
                    "event_lines": ctx.retrieved_ids.event_lines,
                    "template_ids": ctx.retrieved_ids.template_ids,
                    "kb_refs": ctx.retrieved_ids.kb_refs,
                    "sections_dropped": ctx.sections_dropped,
                    "provisional_kb": ctx.provisional_kb_present},
                   session_id)
        self.audit.append(
            f"assembled: {ctx.token_estimate} tok, "
            f"{len(ctx.retrieved_ids.template_ids)} tpl / "
            f"{len(ctx.retrieved_ids.event_lines)} ev, "
            f"dropped={ctx.sections_dropped}")
        # The §16 hard guarantee — provably fits the chat budget.
        validate_retrieved_context(ctx, input_budget(self.config))

    def _emit(self, event_type: str, payload: dict,
              session_id: str | None) -> None:
        """§12: every retrieval row is stamped with ``session_id`` (G3:
        batch rows are NULL, chat rows carry the session). Best-effort."""
        try:
            self._sink.audit(event_type, payload, session_id)
        except Exception:
            pass
