"""The chat answer-generation frame — the prompt retrieval_design.md §6
explicitly deferred to this layer (*"the answer-generation prompt belongs to
chat (Interaction doc)"*).

Single-source discipline: retrieval already owns the *grounding* contract
("answer using ONLY the context; do not guess; provisional KB must not raise
confidence") as its §8.2 never-dropped, budget-counted ``[SYSTEM]`` block.
Re-authoring a second grounding prompt here would let the two drift and would
silently void Retrieval's §16 budget invariant. So the answer call's system
message *is* ``retrieval.prompt.build_system_prompt()`` verbatim — the
``RetrievedContext.text`` (which embeds the same block for its budget proof)
is passed untouched as the user message; the model takes the authoritative
instruction from the real system role.

The Interaction layer's v1 contribution is the *wiring*, not a new prompt;
this module exists so that contract is explicit and versioned.
"""

from __future__ import annotations

from ..retrieval.prompt import build_system_prompt

# Bumped on any change to how the answer call is framed (model-role
# assignment, added instructions). Distinct from RETRIEVAL_PROMPT_VERSION:
# a finding/answer records which produced it, so a regression is detectable.
ANSWER_PROMPT_VERSION = "v1"


def answer_system_prompt() -> str:
    """The system message for the answer-generation call. Single-sourced
    from Retrieval's locked grounding frame (see module docstring) — stable
    for a given ``ANSWER_PROMPT_VERSION`` + ``RETRIEVAL_PROMPT_VERSION``."""
    return build_system_prompt()
