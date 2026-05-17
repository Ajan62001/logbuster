"""LLM client abstraction — §6, §10 of enrichment_design.md.

The enrichment layer's only external dependency. Mirrors the clustering
layer's "optional engine, graceful degradation" stance: the reference
backend is a local Ollama server reached over stdlib ``urllib`` (no new
dependency), and the client is *injectable* so tests and benchmarks drive
the layer deterministically without a model running.

Two failure classes the layer treats differently (§10):

* ``LLMUnreachable`` — service down/refused. The layer stops calling and
  marks every remaining template SKIPPED "service unavailable". No crash.
* ``LLMTimeout``     — a single call took too long. The layer splits the
  batch and retries; at batch size 1 the template becomes FAILED.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Callable

from .config import LLMConfig


class LLMError(Exception):
    """Base for all LLM transport failures."""


class LLMUnreachable(LLMError):
    """Service down / connection refused → §10 graceful whole-layer skip."""


class LLMTimeout(LLMError):
    """Per-call timeout → §10 split-and-retry path."""


class LLMClient(ABC):
    @abstractmethod
    def complete(self, system: str, user: str) -> str:
        """Return the model's raw text completion, or raise an ``LLMError``.
        Implementations must not retry — retry/degradation is the layer's
        job (§5.4) so it stays in one place."""


class OllamaClient(LLMClient):
    """Local Ollama backend via ``POST /api/chat`` (stdlib only)."""

    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg

    def complete(self, system: str, user: str) -> str:
        url = self.cfg.base_url.rstrip("/") + "/api/chat"
        payload = json.dumps({
            "model": self.cfg.model_name,
            "stream": False,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "options": {
                "temperature": self.cfg.temperature,
                "num_predict": self.cfg.max_tokens_per_call,
            },
        }).encode()
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(
                    req, timeout=self.cfg.timeout_seconds) as r:
                body = r.read()
        except socket.timeout as e:
            raise LLMTimeout(f"timeout after {self.cfg.timeout_seconds}s") \
                from e
        except urllib.error.HTTPError as e:
            # HTTPError is a URLError subclass — catch it first so the 4xx/5xx
            # body (Ollama's actual reason, e.g. "model not found, try
            # pulling it first") reaches the audit log, not just "Bad
            # Request". Still LLMUnreachable: a misconfigured endpoint
            # shouldn't be hammered 50× (§10).
            try:
                detail = e.read().decode("utf-8", "replace").strip()[:300]
            except Exception:
                detail = str(e.reason)
            raise LLMUnreachable(
                f"{url} HTTP {e.code}: {detail or e.reason}") from e
        except urllib.error.URLError as e:
            # A socket timeout can also surface wrapped in URLError.
            if isinstance(e.reason, socket.timeout):
                raise LLMTimeout(str(e)) from e
            raise LLMUnreachable(f"{self.cfg.base_url}: {e.reason!r}") from e
        except OSError as e:
            raise LLMUnreachable(repr(e)) from e
        try:
            return json.loads(body)["message"]["content"]
        except (ValueError, KeyError, TypeError) as e:
            # Reachable but unintelligible envelope — treat as an empty
            # completion so §7 validation drives the retry, not a crash.
            raise LLMError(f"unparseable response envelope: {e!r}") from e


class CallableLLMClient(LLMClient):
    """Adapter wrapping a ``(system, user) -> str`` callable. The injection
    seam for tests/benchmarks — the same role the ``Boom`` fake plays for
    the clustering miner. The callable may raise ``LLMError`` subclasses to
    exercise the §10 failure modes."""

    def __init__(self, fn: Callable[[str, str], str]) -> None:
        self._fn = fn

    def complete(self, system: str, user: str) -> str:
        return self._fn(system, user)
