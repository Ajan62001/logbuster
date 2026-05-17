"""The vector index — §6 of retrieval_design.md (resolves Storage §14.2).

What is embedded: **template strings, optionally concatenated with their
enrichment description** — never raw events (§6.1; a 50M-line log is a few
thousand templates, so this is bounded and cheap; mirrors Clustering's
"embed templates not lines").

Storage: a **sidecar** next to the episodic DB, ``<logfile>.vec`` (§6.2). A
corrupt index never risks episodic data. The contract Storage §14.2 left
open is exactly "sidecar, rebuildable" — fully rebuildable from
templates+enrichments at any time, *procedural-flavored* (an accelerator,
never a source of truth): corrupt/missing → rebuild, never error (§6.3 /
§13, same stance as the procedural caches).

Embedding model: small and local. The design names an ``all-MiniLM-L6-v2``-
class model; the *exact* embedder is an **injectable drop-in** (the same
"optional engine, graceful degradation" stance the clustering ``Boom`` miner
and the enrichment ``OllamaClient`` take). The dependency-free reference is a
deterministic hashing embedder so the vector signal runs with zero new deps
and is byte-deterministic in tests; a real sentence-transformer is a
one-line injection. The model identity is recorded in the sidecar so a model
change forces a rebuild (§6.3, same discipline as the enrichment cache key).

The index is a flat exact cosine store (the design's "FAISS flat" tier).
Brute force over a few thousand templates is bounded; an ANN structure is a
later, drop-in optimisation that does not change this contract.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from abc import ABC, abstractmethod

from .config import RetrievalConfig
from .memory import RetrievalMemory

# Bumped if the sidecar JSON layout changes (forces a rebuild, like a model
# change does — §6.3).
_VEC_FORMAT = 1


class Embedder(ABC):
    """The §6 embedding seam. ``model_id`` is pinned into the sidecar; a
    change forces a rebuild (§6.3)."""

    @property
    @abstractmethod
    def model_id(self) -> str: ...

    @abstractmethod
    def embed(self, texts: list[str]) -> list[list[float]]:
        """One L2-normalized vector per text (so cosine == dot product)."""


def _l2_normalize(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    if n == 0.0:
        return v
    return [x / n for x in v]


class HashingEmbedder(Embedder):
    """Dependency-free reference embedder: signed feature hashing over word
    tokens into a fixed-dim L2-normalized vector. Deterministic (so the
    suite is byte-stable) and good enough to make paraphrase fusion
    *exercisable* without pulling a model — the role the clustering fallback
    miner plays. A real MiniLM-class embedder is an injectable drop-in."""

    def __init__(self, dim: int = 256) -> None:
        self._dim = dim

    @property
    def model_id(self) -> str:
        return f"hashing-v1-d{self._dim}"

    @staticmethod
    def _tokens(text: str) -> list[str]:
        cur, out = [], []
        for ch in text.lower():
            if ch.isalnum():
                cur.append(ch)
            elif cur:
                out.append("".join(cur))
                cur = []
        if cur:
            out.append("".join(cur))
        return out

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for t in texts:
            vec = [0.0] * self._dim
            for tok in self._tokens(t):
                h = hashlib.blake2b(tok.encode(), digest_size=8).digest()
                idx = int.from_bytes(h[:4], "big") % self._dim
                sign = 1.0 if h[4] & 1 else -1.0
                vec[idx] += sign
            out.append(_l2_normalize(vec))
        return out


class VectorIndex:
    """A flat exact cosine store keyed by ``template_id`` (§6). Built from
    templates+enrichments; persisted as the rebuildable ``<logfile>.vec``
    sidecar with the embedder ``model_id`` pinned in the header."""

    def __init__(self, model_id: str,
                 rows: list[tuple[int, list[float]]]) -> None:
        self.model_id = model_id
        self._ids = [tid for tid, _ in rows]
        self._vecs = [v for _, v in rows]

    def __len__(self) -> int:
        return len(self._ids)

    def query(self, vec: list[float], k: int) -> list[tuple[int, float]]:
        """Top-``k`` ``(template_id, cosine)`` for an already-normalized
        query vector. Cosine == dot product (both sides L2-normalized)."""
        scored = []
        for tid, v in zip(self._ids, self._vecs):
            scored.append((tid, sum(a * b for a, b in zip(vec, v))))
        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored[:max(0, k)]

    # --- sidecar lifecycle (§6.2 / §6.3) ------------------------------

    def save(self, sidecar_path: str) -> None:
        """Best-effort write. A failed sidecar write is non-fatal — the
        index is an accelerator, never a source of truth (§6.3 / §13)."""
        try:
            tmp = sidecar_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"format": _VEC_FORMAT, "model_id": self.model_id,
                           "ids": self._ids, "vecs": self._vecs}, fh)
            os.replace(tmp, sidecar_path)
        except OSError:
            pass

    @classmethod
    def load(cls, sidecar_path: str,
             expect_model_id: str) -> "VectorIndex | None":
        """Load only if present, parseable, current-format, and built with
        the expected model. Any mismatch ⇒ ``None`` (caller rebuilds — never
        an error, §6.3)."""
        if not os.path.exists(sidecar_path):
            return None
        try:
            with open(sidecar_path, encoding="utf-8") as fh:
                obj = json.load(fh)
            if (obj.get("format") != _VEC_FORMAT
                    or obj.get("model_id") != expect_model_id):
                return None
            ids = obj["ids"]
            vecs = obj["vecs"]
            if len(ids) != len(vecs):
                return None
            return cls(obj["model_id"], list(zip(ids, vecs)))
        except (OSError, ValueError, KeyError, TypeError):
            return None                      # corrupt ⇒ rebuild, never crash


def build_vector_index(mem: RetrievalMemory,
                       embedder: Embedder) -> VectorIndex:
    """§6.1/§6.3: embed every template string ⊕ its enrichment description.
    Pure and rebuildable — the same inputs always yield the same index."""
    templates = mem.all_templates()
    texts: list[str] = []
    ids: list[int] = []
    for t in templates:
        enr = mem.get_enrichment(t.template_id)
        desc = enr.description if enr is not None and enr.description else ""
        texts.append((t.template_str + " " + desc).strip())
        ids.append(t.template_id)
    vecs = embedder.embed(texts) if texts else []
    return VectorIndex(embedder.model_id, list(zip(ids, vecs)))


def sidecar_path_for(logfile_path: str, cfg: RetrievalConfig) -> str:
    """§6.2: ``<logfile>.vec`` next to the log (not inside ``<logfile>.db``)."""
    return os.path.abspath(logfile_path) + cfg.vector.sidecar_suffix


def load_or_build(mem: RetrievalMemory, cfg: RetrievalConfig,
                  embedder: Embedder | None,
                  logfile_path: str | None) -> VectorIndex | None:
    """§6.3/§6.4: return a usable index, or ``None`` so the vector signal
    yields nothing and fusion proceeds on the other two (degrade, never
    fail). Disabled config or no embedder ⇒ ``None``. A present, current
    sidecar is reused; otherwise it is rebuilt (and re-saved if a path is
    known)."""
    if not cfg.vector.enabled or embedder is None:
        return None
    path = (sidecar_path_for(logfile_path, cfg)
            if logfile_path is not None else None)
    if path is not None:
        idx = VectorIndex.load(path, embedder.model_id)
        if idx is not None:
            return idx
    idx = build_vector_index(mem, embedder)
    if path is not None:
        idx.save(path)
    return idx
