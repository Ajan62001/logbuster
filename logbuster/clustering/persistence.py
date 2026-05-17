"""Procedural-memory persistence — §7 of clustering_design.md.

Per tool we keep a Drain3 state file plus a small ``.meta.json`` sidecar.
The sidecar drives the §7.4 invalidation paths: manual clear, age, and
mask/param-config change. Corrupt-file invalidation is handled by the miner
(it catches the load failure and starts fresh).
"""

from __future__ import annotations

import json
import os
import time

SCHEMA = "v0.1"


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def tool_paths(base: str, tool: str, fallback: bool = False) -> tuple[str, str]:
    """Return (state_file, meta_file) for a tool under ``base``."""
    d = _expand(base)
    ext = "fallback.json" if fallback else "json"
    return os.path.join(d, f"{tool}.{ext}"), os.path.join(d, f"{tool}.meta.json")


def ensure_dir(base: str) -> None:
    os.makedirs(_expand(base), exist_ok=True)


def clear_tool(base: str, tool: str) -> bool:
    """§7.4.1 manual invalidation. Returns True if anything was removed."""
    removed = False
    for fb in (False, True):
        state, meta = tool_paths(base, tool, fb)
        for p in (state, meta):
            if os.path.exists(p):
                os.remove(p)
                removed = True
    return removed


def should_load(base: str, tool: str, mask_hash: str,
                 max_age_days: int, fallback: bool = False) -> tuple[bool, str]:
    """Decide whether the saved tree is usable. Invalidating cases delete
    the stale files so the miner starts genuinely fresh and overwrites on
    the next save. Returns (load, reason)."""
    state, meta = tool_paths(base, tool, fallback)
    if not os.path.exists(state):
        return False, "fresh"

    age_days = (time.time() - os.path.getmtime(state)) / 86400.0
    if age_days > max_age_days:                       # §7.4.2 age
        _remove(state, meta)
        return False, "aged"

    try:
        with open(meta) as f:
            m = json.load(f)
    except (OSError, ValueError):
        _remove(state, meta)
        return False, "meta-missing"

    if m.get("schema") != SCHEMA or m.get("mask_hash") != mask_hash:
        _remove(state, meta)                          # §7.4.3 mask change
        return False, "config-changed"
    return True, "loaded"


def write_meta(base: str, tool: str, mask_hash: str,
               fallback: bool = False) -> None:
    _, meta = tool_paths(base, tool, fallback)
    with open(meta, "w") as f:
        json.dump({"schema": SCHEMA, "mask_hash": mask_hash,
                   "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S")}, f)


def _remove(*paths: str) -> None:
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass
