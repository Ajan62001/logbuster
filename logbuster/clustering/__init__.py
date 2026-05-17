"""logbuster.clustering — clustering layer (clustering_design.md v0.1).

Consumes the parser's Event stream, assigns stable template ids via Drain3
(stdlib fallback if unavailable), and maintains the Template catalog.
"""

from .config import ClusteringConfig, Drain3Params, MaskRule
from .layer import ClusteringLayer
from .masking import Masker
from .template import Template, TemplateCatalog

__all__ = [
    "ClusteringLayer",
    "ClusteringConfig",
    "Drain3Params",
    "MaskRule",
    "Masker",
    "Template",
    "TemplateCatalog",
]
