"""Parser registry and selection — §7 of parser_design.md.

Import-time populated. Adding a tool is one registration line plus its
parser class.
"""

from __future__ import annotations

from .base import Parser
from .parsers import GenericParser, InnovusParser

PARSER_REGISTRY: dict[str, Parser] = {
    "innovus": InnovusParser(),
    # future: "genus", "dc", "pt", "vcs", ...
}

GENERIC_PARSER: Parser = GenericParser()

# §4 thresholds.
USE_THRESHOLD = 0.7          # >= : use the parser
LOW_CONF_THRESHOLD = 0.3     # >= : use it but flag low confidence


def select_parser(sample_lines: list[str]) -> tuple[Parser, float, bool]:
    """Pick the best parser for a sample.

    Returns ``(parser, score, low_confidence)``. Mirrors the §7 snippet
    (0.3 cutoff to a specific parser) and layers the §4 0.7/0.3 bands on
    top via the ``low_confidence`` flag.
    """
    scores = [(p, p.detect(sample_lines)) for p in PARSER_REGISTRY.values()]
    best_parser, best_score = max(
        scores, key=lambda x: x[1], default=(None, 0.0)
    )
    if best_parser is not None and best_score >= LOW_CONF_THRESHOLD:
        return best_parser, best_score, best_score < USE_THRESHOLD
    return GENERIC_PARSER, 0.5, False
