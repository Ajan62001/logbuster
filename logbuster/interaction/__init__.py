"""logbuster.interaction — the Interaction layer (first cut).

retrieval_design.md §6/§14 deferred this layer: *"the chat REPL UX … the
answer-generation prompt belongs to chat (Interaction doc); Interaction
(next) consumes ``RetrievedContext``, owns the REPL, answer-gen prompt,
history storage, ``audit --session``."* This package is that consumer.

It owns only what retrieval handed off — it does **not** re-rank, re-embed,
or re-budget (those are locked in Retrieval and must stay single-sourced):

* the answer-generation LLM call over a frozen ``RetrievedContext``
  (:mod:`.prompt` — the grounding frame is single-sourced from
  ``retrieval.prompt.build_system_prompt`` so it cannot drift),
* the §10 conversational-memory list (``ConversationTurn``), so a follow-up
  resolves against the prior turn's *actual* retrieved ids,
* the §12 / G3 chat audit trail — every turn stamped with ``session_id``
  into the *same* ``audit_log`` (the ``EpisodicDAO`` is a drop-in
  ``AuditSink``), batch rows staying ``session_id IS NULL``.

Like every other layer the engine is injectable (mem / kb / clients / sink),
so the suite runs with no DB and no model; :func:`build_chat_engine` is the
orchestration composition root that wires the real Storage DAOs + the
``<logfile>.vec`` sidecar a prior ``run`` produced.
"""

from __future__ import annotations

from .chat import (ChatAnswer, ChatEngine, ChatError, build_chat_engine,
                    new_session_id)
from .prompt import ANSWER_PROMPT_VERSION, answer_system_prompt

__all__ = [
    "ChatEngine",
    "ChatAnswer",
    "ChatError",
    "build_chat_engine",
    "new_session_id",
    "answer_system_prompt",
    "ANSWER_PROMPT_VERSION",
]
