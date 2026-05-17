"""The LLM client abstraction — §5 of orchestration_design.md.

Every LLM-touching doc assumed "an Ollama client"; none specified the
interface, where retry/timeout lives, or how per-layer model routing works.
It is owned here, with one reconciliation against the shipped layers made
explicit:

**DECISION (the §5.1 contract vs the frozen seam).** §5.1 specifies
``complete(*, layer, prompt, json_mode, max_tokens) -> LLMResult``. The
already-shipped Enrichment / Analysis / Retrieval layers code against the
*frozen* ``enrichment.llm.LLMClient`` seam — ``complete(system, user) -> str``
that *raises* ``LLMTimeout`` / ``LLMUnreachable`` so each layer's own
degradation table (Enrichment §10 whole-layer skip, Analysis §8.4 halt) can
fire. Rewriting those call sites to the §5.1 signature would churn three
shipped layers and ~280 green tests for no behavioural gain — violating
"add the layer, don't destabilise shipped ones". So:

* :class:`OrchestratedLLMClient` is a **per-layer-bound** adapter that *is* a
  drop-in for the frozen seam (``complete(system, user) -> str``). The
  pipeline constructs one per layer, binding the §7.2 model resolution at
  construction — the layer never names a model, exactly as §5.1 intends.
* It owns the §5.1 split: **transport** failure (timeout / connection) is
  retried *here* with backoff, up to ``max_retries``, then the typed error
  is re-raised so the layer's *semantic* handling is unchanged. The shipped
  ``OllamaClient`` explicitly does *not* retry ("retry is the layer's job") —
  that job is now the orchestration client's, in one place.
* :class:`LLMResult` and the :class:`LLMClient` ``Protocol`` are the §5.1
  contract as documentation and for the introspective, never-raising
  ``result`` path (§5.3: the client never crashes the process). Every
  round-trip records an :class:`LLMResult` for operational logging (§6).

``json_mode`` (audit A6 mitigation) is wired but **default-off** in v1
(DECISION): the shipped Enrichment/Analysis prompts and their byte-stable
tests were tuned without Ollama structured-output; flipping it on globally
would invalidate those goldens. It is opt-in per the spike (§9.2) outcome.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ..enrichment.config import LLMConfig as TransportConfig
from ..enrichment.llm import (LLMClient as _FrozenSeam, LLMError, LLMTimeout,
                              LLMUnreachable, OllamaClient)
from .config import LLMSettings
from .oplog import OpLog


@dataclass
class LLMResult:
    """§5.1 result. ``model`` is the model *actually* used (post per-layer
    resolution). ``ok=False`` carries the transport reason in ``error``; the
    raising seam still raises, but every attempt is also recorded here so
    operational logging (§6) sees latency / model / outcome without the
    layers having to report it."""

    text: str
    model: str
    latency_s: float
    ok: bool
    error: str | None = None
    attempts: int = 1


@runtime_checkable
class LLMClient(Protocol):
    """The §5.1 conceptual interface. ``OrchestratedLLMClient`` satisfies the
    *frozen* ``complete(system, user) -> str`` seam the shipped layers use;
    this Protocol documents the design's contract and the introspective
    ``result`` path. ``layer`` is bound at construction (per-layer client),
    so it is not a per-call argument here — the resolution still happens
    exactly once, by layer name (§7.2)."""

    def complete(self, system: str, user: str) -> str: ...

    def result(self, system: str, user: str) -> LLMResult: ...


class _JsonOllama(OllamaClient):
    """Audit A6: Ollama structured-output. Identical request to the shipped
    transport plus ``format=json`` — kept a hair's-breadth from the proven
    client and opt-in only, so the default path is byte-identical to what the
    enrichment/analysis suites validate."""

    def complete(self, system: str, user: str) -> str:
        import socket
        url = self.cfg.base_url.rstrip("/") + "/api/chat"
        payload = json.dumps({
            "model": self.cfg.model_name,
            "stream": False,
            "format": "json",                   # the only delta vs base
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
            raise LLMTimeout(
                f"timeout after {self.cfg.timeout_seconds}s") from e
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace").strip()[:300]
            except Exception:
                detail = str(e.reason)
            raise LLMUnreachable(
                f"{url} HTTP {e.code}: {detail or e.reason}") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, socket.timeout):
                raise LLMTimeout(str(e)) from e
            raise LLMUnreachable(
                f"{self.cfg.base_url}: {e.reason!r}") from e
        except OSError as e:
            raise LLMUnreachable(repr(e)) from e
        try:
            return json.loads(body)["message"]["content"]
        except (ValueError, KeyError, TypeError) as e:
            raise LLMError(f"unparseable response envelope: {e!r}") from e


class OrchestratedLLMClient(_FrozenSeam):
    """Per-layer-bound, retrying, model-resolving LLM client. A drop-in for
    ``EnrichmentLayer(cfg, client)`` / ``AnalysisLayer(mem, kb, cfg, client)``
    / Retrieval's ``intent_client`` — it *is* an ``enrichment.llm.LLMClient``.
    """

    def __init__(self, llm: LLMSettings, layer: str,
                 layer_llm_cfg: TransportConfig, *,
                 oplog: OpLog | None = None,
                 json_mode: bool = False) -> None:
        self.layer = layer
        self.model = llm.model_for(layer)       # §7.2 resolution, once
        self._max_retries = max(0, llm.max_retries)
        self._backoff = max(0.0, llm.retry_backoff_s)
        self._oplog = oplog
        # Transport config: the layer's own tuned values (temperature,
        # max_tokens — semantic, kept) over [llm]'s shared transport facts
        # (base_url, the resolved model, the request timeout).
        tcfg = TransportConfig(
            model_name=self.model,
            temperature=layer_llm_cfg.temperature,
            timeout_seconds=llm.request_timeout_s,
            max_tokens_per_call=layer_llm_cfg.max_tokens_per_call,
            base_url=llm.base_url)
        self._transport = (_JsonOllama(tcfg) if json_mode
                           else OllamaClient(tcfg))
        self.last_result: LLMResult | None = None
        self.results: list[LLMResult] = []      # §6 observability

    # --- the frozen seam (what shipped layers call) -------------------

    def complete(self, system: str, user: str) -> str:
        """§5.1 transport split: retry timeout/connection here (up to
        ``max_retries``, backoff), then re-raise the typed error so the
        layer's *semantic* degradation (its concern) is untouched. Bad-JSON
        retry stays in the layer; this only owns transport."""
        res = self._run(system, user, raising=True)
        return res.text

    # --- the §5.1 introspective path (never raises, §5.3) -------------

    def result(self, system: str, user: str) -> LLMResult:
        """The Protocol-shaped call: returns ``ok=False`` instead of raising
        (the client "never crashes the process" — §5.3). For callers that
        want the structured outcome rather than the frozen seam."""
        return self._run(system, user, raising=False)

    # --- shared transport core ----------------------------------------

    def _run(self, system: str, user: str, *, raising: bool) -> LLMResult:
        if self._oplog is not None:
            self._oplog.debug_prompt(self.layer, system + "\n" + user)
        attempt = 0
        t0 = time.monotonic()
        while True:
            attempt += 1
            try:
                text = self._transport.complete(system, user)
                res = LLMResult(text=text, model=self.model,
                                latency_s=time.monotonic() - t0, ok=True,
                                attempts=attempt)
                self._record(res)
                return res
            except (LLMTimeout, LLMUnreachable) as e:
                # Transport failure — the class §5.1 says is the client's.
                if attempt <= self._max_retries:
                    if self._oplog is not None:
                        self._oplog.warn(
                            "llm[%s] %s (attempt %d/%d) — retrying",
                            self.layer, type(e).__name__, attempt,
                            self._max_retries + 1)
                    if self._backoff:
                        time.sleep(self._backoff * (2 ** (attempt - 1)))
                    continue
                res = LLMResult(text="", model=self.model,
                                latency_s=time.monotonic() - t0, ok=False,
                                error=f"{type(e).__name__}: {e}",
                                attempts=attempt)
                self._record(res)
                if raising:
                    raise
                return res
            except LLMError as e:
                # Reachable but unintelligible envelope: not a transport
                # class to retry. Shipped layers map this to an empty
                # response (Analysis §8.4) — preserve that exactly.
                res = LLMResult(text="", model=self.model,
                                latency_s=time.monotonic() - t0, ok=False,
                                error=f"LLMError: {e}", attempts=attempt)
                self._record(res)
                if raising:
                    raise
                return res

    def _record(self, res: LLMResult) -> None:
        self.last_result = res
        self.results.append(res)
        if self._oplog is not None:
            if res.ok:
                self._oplog.debug(
                    "llm[%s] ok model=%s %.2fs (attempt %d)",
                    self.layer, res.model, res.latency_s, res.attempts)
            else:
                self._oplog.warn(
                    "llm[%s] failed model=%s after %d attempt(s): %s",
                    self.layer, res.model, res.attempts, res.error)


def ping_model(base_url: str, model: str, timeout_s: float = 5.0
               ) -> tuple[bool, str]:
    """§4 preflight DECISION: every model named in ``[llm]`` /
    ``[llm.per_layer]`` must answer a trivial Ollama ping *before* phase 1.

    Asks ``GET /api/tags`` (cheap, no generation) and checks the model is
    actually installed. Returns ``(ok, detail)``; ``detail`` is the
    actionable reason on failure ("pull it first" is the usual fix), the same
    actionable-message stance the storage errors take. Never raises — the
    caller decides whether a miss is fatal.
    """
    url = base_url.rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as r:
            body = json.loads(r.read())
    except urllib.error.HTTPError as e:
        return False, f"{url} HTTP {e.code}"
    except urllib.error.URLError as e:
        return False, f"{base_url} unreachable: {e.reason!r}"
    except (OSError, ValueError) as e:
        return False, f"{base_url}: {e!r}"
    installed = {m.get("name", "") for m in body.get("models", [])}
    # Ollama tags carry the ``:tag``; accept an exact match or a bare-name
    # match (``qwen2.5:7b-instruct`` vs a default ``:latest`` install).
    bare = model.split(":")[0]
    if model in installed or any(n.split(":")[0] == bare
                                 for n in installed):
        return True, f"{model} present"
    return False, (f"model {model!r} not installed on {base_url} "
                   f"(have: {sorted(installed) or 'none'}); "
                   f"`ollama pull {model}` first")
