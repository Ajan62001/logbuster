"""Session-file lifecycle — §7.4 of orchestration_design.md.

**DECISION (§7.4): sessions are capped, not garbage-collected.**
``~/.logagent/sessions/`` keeps the most recent ``[knowledge_base].
max_sessions`` (default 50); on save, the oldest beyond the cap are deleted.
**No age-based expiry** — a user's saved investigation must not vanish merely
for being old. ``logagent clean --sessions`` clears all. Minimal,
predictable, no surprise data loss within the cap.

The session *content* is the Interaction layer's (the chat REPL, out of v1
scope). v1 writes a small run manifest so the cap/clean *mechanism* is
implemented and exercised — not merely specified — and the Interaction layer,
when written, reuses these helpers unchanged.
"""

from __future__ import annotations

import json
import os
import time

from .config import Config


def _sessions_dir(cfg: Config) -> str:
    return cfg.storage.sessions_dir


def save_session(cfg: Config, session_id: str, payload: dict) -> str:
    """Persist a session manifest and enforce the §7.4 cap. Returns the path
    written. Best-effort on the cap (a delete failure must not fail the run
    it only bookkeeps); fatal only if the manifest itself cannot be written
    when explicitly requested."""
    d = _sessions_dir(cfg)
    os.makedirs(d, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "._-" else "_"
                   for c in session_id) or "session"
    path = os.path.join(d, f"{safe}.json")
    body = dict(payload)
    body.setdefault("session_id", session_id)
    body["saved_at"] = time.time()
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(body, fh, indent=2, default=str)
    cap_sessions(cfg)
    return path


def cap_sessions(cfg: Config) -> int:
    """Delete oldest sessions beyond ``max_sessions`` (by mtime — newest
    kept). Returns the number removed. Never age-expires (the §7.4
    DECISION)."""
    d = _sessions_dir(cfg)
    if not os.path.isdir(d):
        return 0
    files = [os.path.join(d, f) for f in os.listdir(d)
             if f.endswith(".json")]
    keep = cfg.knowledge_base.max_sessions
    if len(files) <= keep:
        return 0
    files.sort(key=lambda p: os.path.getmtime(p))   # oldest first
    removed = 0
    for p in files[:len(files) - keep]:
        try:
            os.remove(p)
            removed += 1
        except OSError:
            pass                                    # best-effort (no §6 spam)
    return removed


def clear_sessions(cfg: Config) -> int:
    """``logagent clean --sessions`` — drop them all. Returns the count."""
    d = _sessions_dir(cfg)
    if not os.path.isdir(d):
        return 0
    removed = 0
    for f in os.listdir(d):
        if f.endswith(".json"):
            try:
                os.remove(os.path.join(d, f))
                removed += 1
            except OSError:
                pass
    return removed
