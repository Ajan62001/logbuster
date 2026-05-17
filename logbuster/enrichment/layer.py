"""The enrichment layer — §1, §5, §10, §11 of enrichment_design.md.

Orchestrates: triage (§4) → cache lookup (§8) → tool-grouped, priority-
ordered batching (§5) → LLM call → validation (§7) → graceful degradation
(§5.3/§5.4/§10). One ``Enrichment`` record per input template, always —
SKIPPED/FAILED are *states*, never silent absences (§3, §4.3).

The layer is one-directional (§11): it reads the ``Template`` catalog and
returns ``Enrichment`` records. As a convenience it also backfills the
catalog's pre-existing ``enriched_*`` hint fields for OK/CACHED templates;
the returned list remains the canonical product.
"""

from __future__ import annotations

from datetime import datetime

from ..clustering.template import Template
from .cache import EnrichmentCache, cache_key
from .config import EnrichmentConfig
from .llm import LLMClient, LLMError, LLMTimeout, LLMUnreachable, OllamaClient
from .prompt import (PROMPT_VERSION, STRICT_PREFIX, build_system_prompt,
                     build_user_prompt)
from .schema import (Enrichment, EnrichmentStatus, SemanticCategory,
                     validate_enrichment)
from .triage import dominant_severity, triage
from .validation import validate_response

# Highest first → §5.2 "most important enrichments done first".
_SEV_RANK = {"FATAL": 5, "ERROR": 4, "WARN": 3,
             "INFO": 2, "NOTE": 1, "DEBUG": 0}


class EnrichmentLayer:
    def __init__(self, config: EnrichmentConfig | None = None,
                 client: LLMClient | None = None, *,
                 kb_known_message_ids: set[str] | None = None) -> None:
        self.config = config or EnrichmentConfig()
        self._client = client            # lazily built (Ollama) if needed
        self._kb = kb_known_message_ids
        self.audit: list[str] = []
        self._cache: EnrichmentCache | None = None
        self._sys = build_system_prompt()

    # --- public entry point -------------------------------------------

    def enrich(self, templates: list[Template]) -> list[Enrichment]:
        """Return one ``Enrichment`` per template, ordered by template_id."""
        cfg = self.config
        out: dict[int, Enrichment] = {}
        by_id = {t.template_id: t for t in templates}

        # §4.4 / §9: whole-layer off → everything SKIPPED, no model touched.
        if not cfg.enabled or cfg.enrich_none:
            reason = "enrich-none" if cfg.enrich_none else "enrichment-disabled"
            self.audit.append(f"enrich: layer off ({reason}), "
                              f"{len(templates)} templates skipped")
            for t in templates:
                out[t.template_id] = self._skipped(t.template_id, reason)
            return self._finalize(out, by_id)

        self._cache = EnrichmentCache(cfg.cache_path, cfg.llm.model_name,
                                      self.audit)

        # --- triage (§4) + cache lookup (§8.3) ------------------------
        work: list[Template] = []
        n_skip = n_hit = 0
        for t in templates:
            do, reason = triage(t, cfg, self._kb)
            if not do:
                out[t.template_id] = self._skipped(t.template_id, reason)
                n_skip += 1
                continue
            key = cache_key(t.template_str or "", cfg.llm.model_name,
                            cfg.prompt_version, t.tool)
            cached = self._cache.get(key)
            if cached is not None:
                cached.template_id = t.template_id
                out[t.template_id] = cached
                n_hit += 1
            else:
                work.append(t)
        self.audit.append(
            f"enrich: triaged {len(work) + n_hit}/{len(templates)} "
            f"(cache hits={n_hit} misses={len(work)} skipped={n_skip})")

        # --- batched LLM enrichment (§5) ------------------------------
        if work:
            self._run_all(work, out)

        # Any template left unresolved (service died mid-run) → SKIPPED,
        # never silently missing. Already-OK ones were cached, so a re-run
        # resolves them for free (§8.4/§8.6).
        for t in templates:
            out.setdefault(t.template_id,
                           self._skipped(t.template_id, "service unavailable"))
        if self._cache is not None:
            self._cache.close()
        return self._finalize(out, by_id)

    # --- §5 batching + §10 graceful degradation -----------------------

    def _run_all(self, work: list[Template],
                 out: dict[int, Enrichment]) -> None:
        client = self._ensure_client()
        if client is None:                       # §10 service unreachable
            for t in work:
                out[t.template_id] = self._skipped(
                    t.template_id, "service unavailable")
            return

        # §5.2: never mix tools; within a tool, highest severity then
        # highest count first so a truncated budget still does what matters.
        by_tool: dict[str, list[Template]] = {}
        for t in work:
            by_tool.setdefault(t.tool, []).append(t)

        size = self.config.batch_size()
        service_down = False
        for tool, ts in by_tool.items():
            ts.sort(key=lambda t: (_SEV_RANK.get(dominant_severity(t), -1),
                                   t.event_count), reverse=True)
            for i in range(0, len(ts), size):
                batch = ts[i:i + size]
                if service_down:
                    for t in batch:
                        out[t.template_id] = self._skipped(
                            t.template_id, "service unavailable")
                    continue
                try:
                    for e in self._run_batch(tool, batch):
                        out[e.template_id] = e
                except LLMUnreachable as ex:     # §10 whole-layer degrade
                    service_down = True
                    self.audit.append(
                        f"enrich: service unavailable ({ex}); remaining "
                        f"templates skipped, pipeline continues")
                    for t in batch:
                        out.setdefault(t.template_id, self._skipped(
                            t.template_id, "service unavailable"))

    def _run_batch(self, tool: str, batch: list[Template], *,
                   stricter: bool = False, attempt: int = 0) -> list[Enrichment]:
        """One LLM call + the §5.3/§5.4/§10 degradation tree. Returns OK and
        FAILED records for ``batch``; raises only ``LLMUnreachable`` (so the
        whole layer can short-circuit)."""
        ids = [t.template_id for t in batch]
        by_id = {t.template_id: t for t in batch}
        user = build_user_prompt(tool, batch)
        try:
            raw = self._client.complete(
                self._sys, (STRICT_PREFIX + user) if stricter else user)
        except LLMTimeout as ex:                 # §10 timeout → split
            return self._on_timeout(tool, batch, attempt, str(ex))
        except LLMUnreachable:
            raise
        except LLMError as ex:                   # bad envelope → like §10 empty
            raw = ""
            self.audit.append(f"enrich batch tool={tool} n={len(batch)} "
                              f"llm error: {ex!r}")

        res = validate_response(raw, ids)
        records: list[Enrichment] = []
        for tid, fields in res.good.items():
            e = self._ok(tid, fields)
            self._cache.put(
                cache_key(by_id[tid].template_str or "",
                          self.config.llm.model_name,
                          self.config.prompt_version, tool), e)
            records.append(e)

        if res.whole_fail is not None:
            records += self._degrade_whole(
                tool, batch, res.whole_fail, stricter, attempt)
            return records

        # §5.3 partial failure: retry the malformed ones individually.
        for tid, reason in res.bad.items():
            records.append(self._retry_individual(tool, by_id[tid], reason))

        self.audit.append(
            f"enrich batch tool={tool} n={len(batch)} -> "
            f"ok={len(res.good)} retried={len(res.bad)}"
            f"{' (stricter)' if stricter else ''}")
        return records

    def _degrade_whole(self, tool: str, batch: list[Template], reason: str,
                        stricter: bool, attempt: int) -> list[Enrichment]:
        """§5.4: stricter retry → split in half → … → batch of 1 → FAILED."""
        max_r = self.config.batching.max_retries_per_batch
        if not stricter and attempt < max_r:
            self.audit.append(
                f"enrich batch tool={tool} n={len(batch)} whole-fail "
                f"({reason}) -> stricter retry")
            return self._run_batch(tool, batch, stricter=True,
                                   attempt=attempt + 1)
        if len(batch) > 1:
            mid = len(batch) // 2
            self.audit.append(
                f"enrich batch tool={tool} n={len(batch)} whole-fail "
                f"({reason}) -> split {mid}/{len(batch) - mid}")
            return (self._run_batch(tool, batch[:mid], attempt=attempt + 1)
                    + self._run_batch(tool, batch[mid:], attempt=attempt + 1))
        # Isolated to a single template and still bad → FAILED (§5.4).
        return [self._failed(batch[0].template_id,
                             f"whole-batch invalid: {reason}")]

    def _on_timeout(self, tool: str, batch: list[Template], attempt: int,
                    detail: str) -> list[Enrichment]:
        """§10 LLM timeout: split the batch; at size 1, FAILED."""
        if len(batch) > 1:
            mid = len(batch) // 2
            self.audit.append(
                f"enrich batch tool={tool} n={len(batch)} timeout "
                f"-> split {mid}/{len(batch) - mid}")
            return (self._run_batch(tool, batch[:mid], attempt=attempt + 1)
                    + self._run_batch(tool, batch[mid:], attempt=attempt + 1))
        return [self._failed(batch[0].template_id, f"llm-timeout: {detail}")]

    def _retry_individual(self, tool: str, t: Template,
                          first_reason: str) -> Enrichment:
        """§5.3: one solo retry for a template malformed inside a good batch.
        Still bad → FAILED with the reason captured."""
        try:
            raw = self._client.complete(
                self._sys, build_user_prompt(tool, [t]))
        except LLMTimeout as ex:
            return self._failed(t.template_id, f"llm-timeout: {ex}")
        except LLMError as ex:
            return self._failed(t.template_id, f"retry error: {ex!r}")
        res = validate_response(raw, [t.template_id])
        if t.template_id in res.good:
            e = self._ok(t.template_id, res.good[t.template_id])
            self._cache.put(
                cache_key(t.template_str or "", self.config.llm.model_name,
                          self.config.prompt_version, tool), e)
            return e
        reason = (res.whole_fail or res.bad.get(t.template_id)
                  or first_reason)
        return self._failed(t.template_id,
                            f"individual retry failed: {reason}")

    # --- record constructors ------------------------------------------

    def _ok(self, tid: int, fields: dict) -> Enrichment:
        return Enrichment(
            template_id=tid, status=EnrichmentStatus.OK,
            confirmed_severity=fields["severity"],
            semantic_category=fields["category"],
            description=fields["description"],
            is_root_cause_indicator=fields["root_cause_indicator"],
            model_name=self.config.llm.model_name,
            prompt_version=self.config.prompt_version,
            enriched_at=datetime.now(), cache_hit=False)

    def _skipped(self, tid: int, reason: str) -> Enrichment:
        # SKIPPED carries no failure_reason (§3); the reason rides the audit
        # log and is the triage label for observability (§4.3).
        return Enrichment(
            template_id=tid, status=EnrichmentStatus.SKIPPED,
            model_name=self.config.llm.model_name,
            prompt_version=self.config.prompt_version,
            enriched_at=datetime.now())

    def _failed(self, tid: int, reason: str) -> Enrichment:
        return Enrichment(
            template_id=tid, status=EnrichmentStatus.FAILED,
            model_name=self.config.llm.model_name,
            prompt_version=self.config.prompt_version,
            enriched_at=datetime.now(), failure_reason=reason)

    # --- helpers ------------------------------------------------------

    def _ensure_client(self) -> LLMClient | None:
        if self._client is None:
            self._client = OllamaClient(self.config.llm)
        return self._client

    def _finalize(self, out: dict[int, Enrichment],
                  by_id: dict[int, Template]) -> list[Enrichment]:
        records = []
        for tid in sorted(out):
            e = out[tid]
            validate_enrichment(e)               # §3 tripwire, never silent
            if e.status in (EnrichmentStatus.OK, EnrichmentStatus.CACHED):
                t = by_id.get(tid)
                if t is not None:                # §11 convenience backfill
                    t.enriched_severity = e.confirmed_severity
                    t.enriched_category = (
                        e.semantic_category.value
                        if isinstance(e.semantic_category, SemanticCategory)
                        else e.semantic_category)
                    t.enriched_description = e.description
            records.append(e)
        return records
