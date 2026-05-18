"""The chat engine + the orchestration composition root for it.

``ChatEngine`` is injectable (retrieval layer + answer client + audit sink),
so the suite drives it with ``InMemoryRetrievalMemory`` + a deterministic
``CallableLLMClient`` and no DB. ``build_chat_engine`` is the real wiring:
it reuses the ``<logfile>.db`` + ``<logfile>.vec`` a prior ``run`` produced,
exactly the way ``Pipeline`` wires every other layer (Storage DAOs are
drop-ins for the retrieval ABCs; the ``EpisodicDAO`` is a drop-in
``AuditSink`` so chat rows land in the same ``audit_log``, G3).

Design fidelity: this layer **consumes** a frozen ``RetrievedContext`` and
never mutates it — re-ranking/re-budgeting is locked in Retrieval and the
§16 budget invariant is proven on the object as retrieval emitted it. Honest
emptiness (§9) is answered *without* a model call: the honest note is the
truthful answer and a model invitation there only risks a hallucinated one.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from ..enrichment.llm import LLMError
from ..retrieval import (ConversationTurn, RetrievalLayer, RetrievedContext,
                          RetrievedIds)
from .prompt import ANSWER_PROMPT_VERSION, answer_system_prompt


class ChatError(RuntimeError):
    """Composition failed (no analyzed DB, stale DB, …). The CLI prints this
    as an actionable message, never a stack trace — the same stance
    ``PreflightError`` takes for the pipeline."""


def new_session_id() -> str:
    """A readable, unique chat session id (also the ``audit_log`` /
    session-manifest key). Time-prefixed so saved sessions sort naturally."""
    return (f"chat-{datetime.now().strftime('%Y%m%d-%H%M%S')}-"
            f"{uuid.uuid4().hex[:4]}")


@dataclass
class ChatAnswer:
    """One answered turn. ``used_llm`` is False on the §9 honest-emptiness
    path and on graceful LLM-unreachable degradation — both return something
    truthful rather than crashing or guessing."""

    text: str
    context: RetrievedContext
    used_llm: bool
    ok: bool = True
    model: str = ""
    latency_s: float = 0.0
    error: str | None = None


@dataclass
class _Generated:
    text: str
    ok: bool
    model: str = ""
    latency_s: float = 0.0
    attempts: int = 0
    error: str | None = None


class ChatEngine:
    """Owns the §10 conversation history and drives one turn:
    retrieve → answer-generate → record → audit.

    ``answer_client`` is any ``enrichment.llm.LLMClient``; an
    ``OrchestratedLLMClient`` (which also exposes the never-raising
    ``result``) is used in production, a ``CallableLLMClient`` in tests.
    ``None`` ⇒ the model is intentionally disabled (``--allow-no-llm``):
    the retrieved context itself is returned, honestly labelled.
    """

    def __init__(self, retrieval: RetrievalLayer, answer_client,
                 *, audit_sink=None, session_id: str | None = None,
                 oplog=None) -> None:
        self.retrieval = retrieval
        self.answer_client = answer_client
        self._sink = audit_sink
        self.session_id = session_id
        self._oplog = oplog
        self.history: list[ConversationTurn] = []
        self._closers: list = []                 # build_chat_engine fills this

    # --- one turn ------------------------------------------------------

    def ask(self, question: str) -> ChatAnswer:
        q = (question or "").strip()
        if not q:
            raise ValueError("empty question")
        now = datetime.now()
        ctx = self.retrieval.retrieve(
            q, session_id=self.session_id, history=self.history)
        # §10: the user turn carries no retrieved_ids; the assistant turn
        # carries this turn's, so a later follow-up resolves against the
        # answer that was actually grounded (RetrievalLayer._prior_*).
        self.history.append(ConversationTurn(
            role="user", content=q, ts=now, retrieved_ids=RetrievedIds()))

        if ctx.empty:                            # §9 — answer honestly, no LLM
            ans = ChatAnswer(
                text=ctx.gap_note or "I don't have enough in this log to "
                "answer that.", context=ctx, used_llm=False)
        elif self.answer_client is None:         # model disabled (--allow-no-llm)
            ans = ChatAnswer(
                text="(model disabled — showing the retrieved context)\n\n"
                + ctx.text, context=ctx, used_llm=False, ok=False,
                error="answer model disabled")
        else:
            g = self._generate(ctx)
            if g.ok:
                ans = ChatAnswer(text=g.text.strip() or "(empty response)",
                                 context=ctx, used_llm=True, ok=True,
                                 model=g.model, latency_s=g.latency_s)
            else:                                # graceful degradation, no crash
                ans = ChatAnswer(
                    text="(the answer model is unreachable — showing the "
                    "retrieved context instead)\n\n" + ctx.text,
                    context=ctx, used_llm=False, ok=False, model=g.model,
                    latency_s=g.latency_s, error=g.error)

        self._emit("chat_answer", {
            "model": ans.model, "latency_s": round(ans.latency_s, 4),
            "ok": ans.ok, "used_llm": ans.used_llm, "empty": ctx.empty,
            "answer_prompt_version": ANSWER_PROMPT_VERSION,
            "error": ans.error})
        self.history.append(ConversationTurn(
            role="assistant", content=ans.text, ts=datetime.now(),
            retrieved_ids=ctx.retrieved_ids))
        return ans

    # --- answer generation --------------------------------------------

    def _generate(self, ctx: RetrievedContext) -> _Generated:
        """One answer call. Prefers the never-raising ``result`` seam
        (``OrchestratedLLMClient``); falls back to the frozen ``complete``
        seam with typed-error mapping so a plain client cannot crash chat."""
        client = self.answer_client
        sys, user = answer_system_prompt(), ctx.text
        if hasattr(client, "result"):
            r = client.result(sys, user)         # §5.3: never raises
            return _Generated(
                text=getattr(r, "text", "") or "", ok=bool(getattr(r, "ok",
                False)), model=getattr(r, "model", "") or "",
                latency_s=float(getattr(r, "latency_s", 0.0) or 0.0),
                attempts=int(getattr(r, "attempts", 0) or 0),
                error=getattr(r, "error", None))
        t0 = time.monotonic()
        try:
            text = client.complete(sys, user)
            return _Generated(text=text or "", ok=True,
                              latency_s=time.monotonic() - t0, attempts=1)
        except LLMError as e:
            return _Generated(text="", ok=False,
                              latency_s=time.monotonic() - t0, attempts=1,
                              error=f"{type(e).__name__}: {e}")

    # --- audit + lifecycle --------------------------------------------

    def _emit(self, event_type: str, payload: dict) -> None:
        """§12 / G3: chat rows stamped with ``session_id`` into the same
        ``audit_log``. Best-effort — an audit-write failure must never sink
        the answer it only observes (mirrors ``RetrievalLayer._emit``)."""
        if self._sink is None:
            return
        try:
            self._sink.audit(event_type, payload, self.session_id)
        except Exception:
            pass

    def close(self) -> None:
        for c in self._closers:
            try:
                c()
            except Exception:
                pass
        self._closers = []


def _chat_llm_cfg():
    """Transport tunables for the answer call (the model itself is resolved
    by ``OrchestratedLLMClient`` via ``llm.model_for(LAYER_CHAT)``). Slightly
    warmer than analysis (0.2) for readable prose; the input is already
    budget-bounded by Retrieval so a modest output cap keeps answers tight."""
    from ..enrichment.config import LLMConfig
    return LLMConfig(temperature=0.2, max_tokens_per_call=800)


def build_chat_engine(logfile: str, cfg, *, oplog=None,
                      session_id: str | None = None,
                      allow_no_llm: bool = False) -> ChatEngine:
    """Wire a ``ChatEngine`` against the ``<logfile>.db`` + ``.vec`` a prior
    ``run`` produced. Storage/orchestration imports are lazy (the codebase's
    "no cross-layer import at module load" discipline — Retrieval never pulls
    in Storage; the composition root does)."""
    import os

    from ..retrieval import HashingEmbedder, kb_from_semantic_dao
    from ..retrieval.memory import InMemoryRetrievalMemory
    from ..storage import EpisodicDAO, SemanticDAO, StorageError
    from ..storage.config import StorageConfig
    from ..orchestration.config import LAYER_CHAT, LAYER_RETRIEVAL_INTENT
    from ..orchestration.llm import OrchestratedLLMClient

    src = os.path.abspath(logfile)
    if not os.path.exists(src):
        raise ChatError(f"{logfile}: no such file")
    db_path = StorageConfig.episodic_db_path(src)
    if not os.path.exists(db_path):
        raise ChatError(
            f"no analyzed database for {logfile} ({db_path} is missing). "
            f"Run `logbuster run {logfile}` first, then chat.")
    try:
        dao = EpisodicDAO.open_or_create(src, cfg.storage)
    except StorageError as e:                    # stale/corrupt DB (G4/§12)
        raise ChatError(str(e)) from e

    total = dao.total_lines()
    templates = dao.all_templates()
    if total <= 0 or not templates:
        dao.close()
        raise ChatError(
            f"{logfile} has no analyzed content yet — run "
            f"`logbuster run {logfile}` to completion first.")

    events = dao.events_in_window(1, total)
    enrichments = [e for t in templates
                   if (e := dao.get_enrichment(t.template_id)) is not None]
    fm = dao.file_meta()
    mem = InMemoryRetrievalMemory(
        events, templates, enrichments, file_path=src, tool=fm.tool)

    sdao = SemanticDAO.open(cfg.storage)
    kb = kb_from_semantic_dao(sdao)
    embedder = HashingEmbedder(cfg.retrieval.vector.fallback_dim)

    intent_client = None if allow_no_llm else OrchestratedLLMClient(
        cfg.llm, LAYER_RETRIEVAL_INTENT, cfg.retrieval.intent.llm,
        oplog=oplog)
    retrieval = RetrievalLayer(
        mem, kb, cfg.retrieval, embedder=embedder,
        intent_client=intent_client, audit_sink=dao, logfile_path=src)

    answer_client = None if allow_no_llm else OrchestratedLLMClient(
        cfg.llm, LAYER_CHAT, _chat_llm_cfg(), oplog=oplog)

    engine = ChatEngine(retrieval, answer_client, audit_sink=dao,
                         session_id=session_id, oplog=oplog)
    engine._closers = [dao.close, sdao.close]
    return engine
