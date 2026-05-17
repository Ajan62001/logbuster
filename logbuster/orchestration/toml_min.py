"""A minimal, dependency-free TOML reader — the loader every prior
``config.py`` deferred "to orchestration" (each says: *"a stdlib TOML loader
is deferred — Python 3.10 has no ``tomllib``"*). Orchestration is where the
config story closes, so the loader lands here.

Scope is deliberately the *documented* config schema (orchestration_design
§3.2) and nothing more: ``# comments``, ``[table]`` / ``[a.b]`` headers,
and ``key = value`` where value is a string, int, float, bool, or a flat
array of those. No multiline strings, no inline tables, no dotted keys, no
datetimes — the schema uses none of them, and a smaller surface is a smaller
thing to get wrong. If the stdlib ``tomllib`` (Python ≥ 3.11) is importable
it is preferred for full correctness; this parser is the 3.10 fallback so
the loader is never a hard version gate.

A malformed file raises :class:`TomlError` with the offending line — config
errors must fail loud and *before* the pipeline does work (§2 principle 6).
"""

from __future__ import annotations

from typing import Any

try:                                            # full parser when available
    import tomllib as _tomllib                  # py311+
except ModuleNotFoundError:                     # pragma: no cover - py310
    _tomllib = None


class TomlError(ValueError):
    """Malformed TOML. Carries the 1-based line number so the operator can
    fix the file rather than guess (the actionable-message stance the
    storage error hierarchy takes)."""


def loads(text: str) -> dict[str, Any]:
    """Parse TOML text into nested dicts. Prefers stdlib ``tomllib``; falls
    back to the documented-subset parser below on Python 3.10."""
    if _tomllib is not None:
        try:
            return _tomllib.loads(text)
        except _tomllib.TOMLDecodeError as e:   # pragma: no cover - py311
            raise TomlError(str(e)) from e
    return _loads_subset(text)


def load(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return loads(fh.read())


# --- the 3.10 fallback subset parser --------------------------------------

def _loads_subset(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    cur = root
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1].strip()
            if not name:
                raise TomlError(f"line {lineno}: empty table header")
            cur = _descend(root, name.split("."), lineno)
            continue
        if "=" not in line:
            raise TomlError(f"line {lineno}: expected 'key = value' or "
                            f"'[table]', got {raw!r}")
        key, _, val = line.partition("=")
        key = key.strip()
        if not key:
            raise TomlError(f"line {lineno}: empty key")
        if key in cur and not isinstance(cur[key], dict):
            raise TomlError(f"line {lineno}: duplicate key {key!r}")
        cur[key] = _value(val.strip(), lineno)
    return root


def _strip_comment(s: str) -> str:
    """Drop a ``#`` comment, but not a ``#`` inside a double-quoted string."""
    out, in_str = [], False
    for ch in s:
        if ch == '"':
            in_str = not in_str
        elif ch == "#" and not in_str:
            break
        out.append(ch)
    return "".join(out)


def _descend(root: dict, parts: list[str], lineno: int) -> dict:
    node = root
    for p in parts:
        p = p.strip()
        if not p:
            raise TomlError(f"line {lineno}: empty table path segment")
        nxt = node.setdefault(p, {})
        if not isinstance(nxt, dict):
            raise TomlError(
                f"line {lineno}: {p!r} is a value, not a table")
        node = nxt
    return node


def _value(tok: str, lineno: int) -> Any:
    if not tok:
        raise TomlError(f"line {lineno}: missing value")
    if tok[0] == '"' and tok[-1] == '"' and len(tok) >= 2:
        return tok[1:-1]
    if tok in ("true", "false"):
        return tok == "true"
    if tok[0] == "[":
        if tok[-1] != "]":
            raise TomlError(f"line {lineno}: unterminated array {tok!r}")
        return [_value(p.strip(), lineno)
                for p in _split_array(tok[1:-1])]
    try:
        return int(tok)
    except ValueError:
        pass
    try:
        return float(tok)
    except ValueError as e:
        raise TomlError(
            f"line {lineno}: cannot parse value {tok!r}") from e


def _split_array(body: str) -> list[str]:
    """Top-level comma split that respects quotes (no nested arrays in the
    schema, so this stays simple)."""
    parts, cur, in_str = [], [], False
    for ch in body:
        if ch == '"':
            in_str = not in_str
            cur.append(ch)
        elif ch == "," and not in_str:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts
