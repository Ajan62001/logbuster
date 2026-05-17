"""Pre-Drain3 token masking — §5 of clustering_design.md.

Masks are applied sequentially in config order (most specific → least
specific, §5.3) so the generic ``<NUM>`` mask never eats digits inside a
coord/net/path. Each rule is gated by a cheap precondition (a substring or
"has a digit" test) so rules that cannot possibly fire never run their regex
— most EDA lines have no ``/``, ``(``, ``0x`` or ``"`` (§10).

Severity tokens and message IDs are not masked here; the parser already
lifted them into structured fields (§5.5).
"""

from __future__ import annotations

import re

from .config import ClusteringConfig

_DIGIT_RE = re.compile(r"[0-9]")

# Cheap necessary-condition for each rule name. None ⇒ needs a digit.
# A rule whose gate is absent from the body is skipped without regex work.
_GATES: dict[str, str | None] = {
    "ts": None, "path": "/", "uuid": "-", "hex": "0x", "ip": ".",
    "libcell": "/", "inst": "/", "coord": "(", "net": None,
    "cell": None, "str": '"', "num": None,
}


class Masker:
    def __init__(self, config: ClusteringConfig) -> None:
        self._config = config
        # tool -> list of (compiled, replacement, gate_char_or_None)
        self._compiled: dict[str, list[tuple[re.Pattern, str, str | None]]] = {}

    def _rules(self, tool: str):
        rules = self._compiled.get(tool)
        if rules is None:
            rules = [
                (re.compile(m.pattern), m.replacement, _GATES.get(m.name))
                for m in self._config.active_masks(tool)
            ]
            self._compiled[tool] = rules
        return rules

    def mask(self, body: str, tool: str) -> str:
        if not body:
            return body
        cap = self._config.truncate_body_chars
        if len(body) > cap:                       # §9 cap data dumps
            body = body[:cap]
        has_digit = _DIGIT_RE.search(body) is not None
        for pattern, repl, gate in self._rules(tool):
            if gate is None:
                if not has_digit:                 # ts/net/cell/num need one
                    continue
            elif gate not in body:
                continue
            body = pattern.sub(repl, body)
        return body
