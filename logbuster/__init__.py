"""logbuster — parser (parser_design.md), clustering (clustering_design.md),
enrichment (enrichment_design.md) and analysis (analysis_design.md) layers,
all v0.1.

Parser layer emits the Event contract; the clustering layer consumes that
Event stream and fills template_id/template_str while building the Template
catalog; the enrichment layer classifies that catalog into Enrichment
records; the analysis layer turns investigation targets into Finding records
and a report. Everything downstream consumes Events / Templates /
Enrichments / Findings.
"""

from .analysis import (AnalysisConfig, AnalysisLayer, Confidence, Finding,
                        FindingKind, InMemoryEpisodicMemory,
                        InMemoryKnowledgeBase, Target)
from .base import Parser
from .clustering import ClusteringConfig, ClusteringLayer, Template
from .driver import FileParser, analyze_file, parse_file
from .enrichment import (Enrichment, EnrichmentConfig, EnrichmentLayer,
                         EnrichmentStatus, SemanticCategory)
from .parsers import GenericParser, InnovusParser
from .registry import GENERIC_PARSER, PARSER_REGISTRY, select_parser
from .schema import SCHEMA_VERSION, Event, Severity, validate_event

__all__ = [
    "Event",
    "Severity",
    "SCHEMA_VERSION",
    "validate_event",
    "Parser",
    "InnovusParser",
    "GenericParser",
    "PARSER_REGISTRY",
    "GENERIC_PARSER",
    "select_parser",
    "FileParser",
    "parse_file",
    "analyze_file",
    "ClusteringLayer",
    "ClusteringConfig",
    "Template",
    "EnrichmentLayer",
    "EnrichmentConfig",
    "Enrichment",
    "EnrichmentStatus",
    "SemanticCategory",
    "AnalysisLayer",
    "AnalysisConfig",
    "Finding",
    "FindingKind",
    "Confidence",
    "Target",
    "InMemoryEpisodicMemory",
    "InMemoryKnowledgeBase",
]
