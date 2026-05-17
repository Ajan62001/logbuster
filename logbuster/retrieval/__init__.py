"""logbuster.retrieval — the Retrieval layer (retrieval_design.md v0.1).

Turns a free-form chat question into a bounded, relevant context for the
answer-generation LLM: heuristic-first intent parsing with one optional
bounded LLM call (§4) → three complementary signals (§5) over a rebuildable
``<logfile>.vec`` sidecar (§6) → weighted-RRF fusion (§7) → KB-enriched,
budget-guaranteed assembly (§8) with honest emptiness (§9) and deterministic
follow-up resolution (§10), every turn stamped into the chat audit trail
(§12). Ranking under uncertainty within a tiny token budget, without an open
LLM reasoning loop — the one genuinely underconstrained problem the design
set out to solve.

Like the rest of the codebase: the memory it reads is exposed through DAO
ABCs (``RetrievalMemory`` / ``RetrievalKB``) with in-memory reference impls,
the embedder and intent LLM are injectable, and the audit sink mirrors
``EpisodicDAO.audit`` — so the whole layer runs with no database and no
model, and a real Storage DAO is a drop-in.
"""

from ..enrichment.llm import (CallableLLMClient, LLMClient, LLMError,
                              LLMTimeout, LLMUnreachable, OllamaClient)
from .assembly import (assemble_context, attach_kb, honest_gap_note,
                       input_budget)
from .config import (BudgetConfig, FusionConfig, IntentConfig, LLMConfig,
                     RetrievalConfig, VectorConfig)
from .fusion import fuse
from .intent import parse_intent
from .layer import RETRIEVAL_AUDIT_EVENTS, RetrievalLayer
from .memory import (AuditSink, InMemoryRetrievalKB, InMemoryRetrievalMemory,
                     ListAuditSink, RetrievalKB, RetrievalMemory,
                     RetrievedKBEntry, kb_from_semantic_dao, severity_meets)
from .prompt import RETRIEVAL_PROMPT_VERSION, build_system_prompt
from .schema import (GAP_NOTE_MAX, RETRIEVAL_SCHEMA_VERSION, Candidate,
                     ConversationTurn, RetrievedContext, RetrievedIds,
                     SchemaError, StructuredIntent, validate_intent,
                     validate_retrieved_context)
from .signals import (keyword_signal, run_signals, structured_signal,
                      vector_signal)
from .vector import (Embedder, HashingEmbedder, VectorIndex,
                     build_vector_index, load_or_build, sidecar_path_for)

__all__ = [
    # schema / contract
    "StructuredIntent",
    "Candidate",
    "RetrievedContext",
    "RetrievedIds",
    "ConversationTurn",
    "SchemaError",
    "validate_intent",
    "validate_retrieved_context",
    "RETRIEVAL_SCHEMA_VERSION",
    "GAP_NOTE_MAX",
    # config
    "RetrievalConfig",
    "LLMConfig",
    "IntentConfig",
    "FusionConfig",
    "VectorConfig",
    "BudgetConfig",
    # memory seam
    "RetrievalMemory",
    "RetrievalKB",
    "InMemoryRetrievalMemory",
    "InMemoryRetrievalKB",
    "RetrievedKBEntry",
    "kb_from_semantic_dao",
    "severity_meets",
    "AuditSink",
    "ListAuditSink",
    # pipeline pieces
    "parse_intent",
    "run_signals",
    "keyword_signal",
    "vector_signal",
    "structured_signal",
    "fuse",
    "attach_kb",
    "assemble_context",
    "honest_gap_note",
    "input_budget",
    "build_system_prompt",
    "RETRIEVAL_PROMPT_VERSION",
    # vector index
    "Embedder",
    "HashingEmbedder",
    "VectorIndex",
    "build_vector_index",
    "load_or_build",
    "sidecar_path_for",
    # layer + transport
    "RetrievalLayer",
    "RETRIEVAL_AUDIT_EVENTS",
    "LLMClient",
    "OllamaClient",
    "CallableLLMClient",
    "LLMError",
    "LLMTimeout",
    "LLMUnreachable",
]
