"""The chat answer-format frame — sketched here only where it constrains
retrieval (retrieval_design.md scope note + §8.1).

The answer-generation prompt proper belongs to the Interaction layer; this
module owns only the small, never-dropped system/answer-format block (§8.2
"System + answer-format instructions, 500, never") and the locked-decision
instruction that provisional KB content must not raise expressed confidence
(§8.1). Words are tunable behind ``RETRIEVAL_PROMPT_VERSION``; the section
order is the contract (assembly.py), not this prose.
"""

from __future__ import annotations

# Bump on any change to the SYSTEM block below (the same §5.3 discipline the
# analysis/enrichment prompts use).
RETRIEVAL_PROMPT_VERSION = "v1"

# §8.2 never-dropped system section. Kept short by design — it has the
# smallest fixed budget and must always fit.
SYSTEM_PROMPT = """\
You answer questions about an EDA tool log using ONLY the context below.
- Ground every statement in the provided templates, events, or KB excerpts.
- If the context does not answer the question, say so plainly — do not guess.
- An entry marked [provisional KB entry — unverified] may inform your answer
  but must NOT increase how confident your answer sounds.
- Be concise and specific to this log; cite template ids / line numbers."""

# §8.1 locked decision, propagated to chat verbatim where provisional KB is
# attached (assembly.py inserts this line only when a provisional entry made
# it into context).
PROVISIONAL_NOTE = (
    "[provisional KB entry — unverified]")


def build_system_prompt() -> str:
    """Stable for a given ``RETRIEVAL_PROMPT_VERSION``."""
    return SYSTEM_PROMPT
