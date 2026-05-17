"""logbuster.storage — the Storage layer (storage_design.md v0.1).

Concrete persistence for episodic, semantic and procedural memory. One
SQLite DB per log (``<logfile>.db``), a shared compiled ``knowledge.db``,
and the procedural caches under ``~/.logagent/``. Every other layer reaches
storage **only through a typed DAO** — the single most important rule in the
design (§2 principle 2): no raw SQL exists outside this package.

The DAOs are deliberate drop-ins for the seams the upstream layers already
code against: ``EpisodicDAO`` satisfies ``analysis.memory.EpisodicMemory``
and ``SemanticDAO`` satisfies ``analysis.memory.KnowledgeBase`` (using the
Analysis ``line_no`` event-id convention), so the whole pipeline runs on a
real DB with no change to the layers — exactly what ``memory.py`` promised.
"""

from .config import StorageConfig
from .episodic import EpisodicDAO, sha256_file
from .procedural import FindingCache, ProceduralDAO
from .schema import (KNOWN_AUDIT_EVENTS, PHASE_NONE, PHASES, SCHEMA_VERSION,
                     KBMessageID, KBProposal, KBRunbook, SchemaError, Stage,
                     StorageCollisionError, StorageCorruptError,
                     StorageError, StorageVersionError, StoredFinding,
                     next_phase, validate_kb_proposal, validate_stage,
                     validate_stored_finding)
from .semantic import SemanticDAO, build_knowledge_db

__all__ = [
    # config
    "StorageConfig",
    # schema / contract
    "SCHEMA_VERSION",
    "PHASES",
    "PHASE_NONE",
    "next_phase",
    "KNOWN_AUDIT_EVENTS",
    "Stage",
    "KBProposal",
    "StoredFinding",
    "KBMessageID",
    "KBRunbook",
    "validate_stage",
    "validate_kb_proposal",
    "validate_stored_finding",
    # errors (§12)
    "StorageError",
    "StorageCollisionError",
    "StorageVersionError",
    "StorageCorruptError",
    "SchemaError",
    # DAOs
    "EpisodicDAO",
    "SemanticDAO",
    "ProceduralDAO",
    "FindingCache",
    "sha256_file",
    "build_knowledge_db",
]
