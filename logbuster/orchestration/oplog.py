"""Operational logging — §6 of orchestration_design.md.

Two log streams exist and are **never conflated** (§6):

* the **audit log** is the agent's decisions, in the DB, for the *user*
  (Agent §6 / Storage ``audit_log``); and
* this **operational log** is the program's behaviour, to stderr/file, for
  the *developer/operator*.

Different audience, different sink, different lifecycle. Orchestration owns
the second only. It must not duplicate audit events — if it is a decision the
user should see, it belongs in the audit log, not stderr (§6).

``redact_prompts`` defaults **on** (§6 DECISION): EDA tool logs are
customer-confidential and an operational log written to a shared file is the
likeliest accidental exfiltration path in the whole system. ``debug`` may log
prompt *sizes* and latencies; it never logs prompt *contents* unless an
operator deliberately sets ``redact_prompts=false``.
"""

from __future__ import annotations

import logging
import sys

from .config import LoggingConfig

_LEVELS = {
    "error": logging.ERROR,
    "warn": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
}

# Records carrying this attribute hold prompt-derived text; the formatter
# drops the message entirely when redaction is on (the safe default — a
# half-redacted prompt is still a leak).
PROMPT_FLAG = "logbuster_prompt"


class RedactingFormatter(logging.Formatter):
    """Replaces any prompt-flagged record's message with a redaction notice
    when redaction is enabled. Non-prompt records pass through unchanged, so
    phase timings / cache hit-rates / model-per-layer (the useful info-level
    signal, §6) are never lost — only the confidential text is."""

    def __init__(self, redact: bool) -> None:
        super().__init__("%(asctime)s %(levelname)s logbuster: %(message)s",
                         datefmt="%H:%M:%S")
        self.redact = redact

    def format(self, record: logging.LogRecord) -> str:
        if self.redact and getattr(record, PROMPT_FLAG, False):
            record = logging.makeLogRecord(record.__dict__)
            record.msg = "[prompt redacted — §6 redact_prompts]"
            record.args = ()
        return super().format(record)


class OpLog:
    """The operator-facing logger. One per run, constructed in preflight from
    the resolved ``[logging]`` config. Thin on purpose — it wraps stdlib
    ``logging`` rather than reinventing it; the value here is the *policy*
    (redaction default, the audit/ops split), not the transport."""

    def __init__(self, cfg: LoggingConfig) -> None:
        self.cfg = cfg
        self._log = logging.getLogger("logbuster")
        self._log.setLevel(_LEVELS[cfg.level])
        self._log.propagate = False
        for h in list(self._log.handlers):      # idempotent re-init per run
            self._log.removeHandler(h)
        fmt = RedactingFormatter(cfg.redact_prompts)
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(fmt)
        self._log.addHandler(stream)
        if cfg.file:
            try:
                fh = logging.FileHandler(cfg.file, encoding="utf-8")
                fh.setFormatter(fmt)
                self._log.addHandler(fh)
            except OSError as e:
                # A bad log *file* must not abort the run it only observes —
                # degrade to stderr-only and say so once (mirrors the audit
                # writer's best-effort stance, never the inverse).
                self._log.warning(
                    "log file %r unusable (%r); stderr only", cfg.file, e)

    # --- level passthroughs -------------------------------------------

    def error(self, msg: str, *a) -> None:
        self._log.error(msg, *a)

    def warn(self, msg: str, *a) -> None:
        self._log.warning(msg, *a)

    def info(self, msg: str, *a) -> None:
        self._log.info(msg, *a)

    def debug(self, msg: str, *a) -> None:
        self._log.debug(msg, *a)

    # --- §6: the one place prompt-derived text may flow ---------------

    def debug_prompt(self, layer: str, prompt: str) -> None:
        """Log a prompt at debug, *flagged* so the redacting formatter can
        drop its body. Size always logged (useful, non-confidential); the
        body only when an operator opted out of redaction."""
        self._log.debug("prompt[%s] %d chars", layer, len(prompt))
        self._log.debug("prompt[%s] body: %s", layer, prompt,
                        extra={PROMPT_FLAG: True})

    def phase(self, name: str, **kv) -> None:
        """Info-level phase marker — the §6 "phase starts/ends, durations,
        cache hit-rates, model used per layer" signal."""
        if kv:
            tail = " " + " ".join(f"{k}={v}" for k, v in kv.items())
        else:
            tail = ""
        self._log.info("phase %s%s", name, tail)
