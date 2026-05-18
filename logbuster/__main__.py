"""Driver CLI: parse a log end-to-end, optionally cluster, enrich, analyze.

    python -m logbuster <logfile> [--events N] [--cluster]
                                  [--cluster-cache DIR] [--top N]
                                  [--enrich] [--enrich-all] [--enrich-none]
                                  [--enrich-model NAME] [--enrich-cache DIR]
                                  [--analyze] [--analyze-report PATH]
                                  [--analyze-max N] [--analyze-debug [PATH]]

Each layer consumes the one before it: ``--enrich`` implies ``--cluster``;
``--analyze`` implies ``--enrich`` (it needs the Enrichment records). With
no reachable LLM the layers degrade gracefully and the command still exits 0.

``--analyze`` seeding note: deciding *what* to investigate is the agent
loop's job (analysis_design.md §3.1), which is out of scope for this layer.
This CLI therefore uses a deliberately trivial stand-in seeder (FATAL /
root-cause-indicator templates, capped) purely to exercise the layer
end-to-end and emit a §10 report. The KB is empty here (KB management is its
own command surface, §14); the report notes the reduced confidence.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter

from .analysis import (AnalysisConfig, AnalysisLayer, FindingKind,
                        InMemoryEpisodicMemory, InMemoryKnowledgeBase,
                        ReportStats, Target)
from .clustering import ClusteringConfig, ClusteringLayer
from .driver import FileParser
from .enrichment import EnrichmentConfig, EnrichmentLayer, EnrichmentStatus


# The Orchestration layer (orchestration_design.md) is the composition root:
# it wires every layer against the real Storage DAOs and drives the §4
# pipeline. ``run`` / ``continue`` / ``clean`` route there. The flag-based
# entry below is the *legacy* single-layer harness the earlier docs shipped
# (in-memory DAOs, stand-in seeder) — kept working verbatim so the README
# examples and the suite are unchanged; the orchestrated path is the one to
# use for a real end-to-end run.
_ORCH_SUBCOMMANDS = {"run", "continue", "clean", "ask", "chat"}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in _ORCH_SUBCOMMANDS:
        from .orchestration.cli import main as orch_main
        return orch_main(args)

    ap = argparse.ArgumentParser(prog="logbuster")
    ap.add_argument("logfile")
    ap.add_argument("--events", type=int, default=0,
                    help="also print the first N parsed events")
    ap.add_argument("--cluster", action="store_true",
                    help="run the clustering layer over the event stream")
    ap.add_argument("--cluster-cache", default=None,
                    help="persistence dir for Drain3 trees "
                         "(default ~/.logagent/drain3/)")
    ap.add_argument("--top", type=int, default=10,
                    help="with --cluster, show the N highest-volume "
                         "templates")
    ap.add_argument("--enrich", action="store_true",
                    help="run the enrichment layer (implies --cluster)")
    ap.add_argument("--enrich-all", action="store_true",
                    help="enrich every template, bypassing triage (§4.4)")
    ap.add_argument("--enrich-none", action="store_true",
                    help="skip the enrichment layer entirely (§4.4)")
    ap.add_argument("--enrich-model", default=None,
                    help="LLM model name (default qwen2.5:7b-instruct)")
    ap.add_argument("--enrich-timeout", type=int, default=None,
                    help="per-call LLM timeout in seconds (default 30); "
                         "raise it for a cold local model's first call")
    ap.add_argument("--enrich-cache", default=None,
                    help="enrichment cache dir "
                         "(default ~/.logagent/enrichment_cache/)")
    ap.add_argument("--analyze", action="store_true",
                    help="run the analysis/RCA layer (implies --enrich); "
                         "writes a §10 report")
    ap.add_argument("--analyze-report", default=None,
                    help="report.md path (default ./<logfile>.report.md)")
    ap.add_argument("--analyze-max", type=int, default=25,
                    help="cap on stand-in seed targets (§13: ~25 findings)")
    ap.add_argument("--analyze-debug", nargs="?", const="", default=None,
                    metavar="PATH",
                    help="capture the full per-target debug trace (prompts, "
                         "raw LLM responses, context/confidence decisions) "
                         "to PATH (default ./<logfile>.debug.md)")
    args = ap.parse_args(argv)

    fp = FileParser(args.logfile)
    stream = fp.events()

    do_analyze = args.analyze
    do_enrich = (args.enrich or args.enrich_all or args.enrich_none
                 or do_analyze)
    layer = None
    if args.cluster or do_enrich:
        cfg = ClusteringConfig()
        if args.cluster_cache:
            cfg.persistence_path = args.cluster_cache
        layer = ClusteringLayer(cfg)
        stream = layer.process(stream)

    # §14: the real Storage layer streams events into a DAO. This reference
    # CLI keeps the parser's bounded-memory ethos *unless* --analyze is
    # asked, which needs the full event set for the in-memory DAO.
    retained: list = []
    shown = 0
    for ev in stream:
        if do_analyze:
            retained.append(ev)
        if shown < args.events:
            tmpl = f" T{ev.template_id}" if ev.template_id else ""
            print(f"  L{ev.line_no:>6} [{ev.severity.value:<7}] "
                  f"{ev.tool}/{ev.stage or '-'}{tmpl} "
                  f"{(ev.message_id or ''):<12} {ev.body[:90]}")
            shown += 1

    out = {"parse": fp.summary()}
    templates = []
    if layer is not None:
        templates = layer.finalize()
        top = sorted(templates, key=lambda t: t.event_count,
                     reverse=True)[:args.top]
        out["clustering"] = {
            "total_templates": len(templates),
            "tools": sorted({t.tool for t in templates}),
            "audit": layer.audit,
            "top_templates": [
                {"id": t.template_id, "tool": t.tool,
                 "count": t.event_count,
                 "is_error": t.is_error_template,
                 "spans_stages": t.spans_multiple_stages,
                 "template": t.template_str[:120]}
                for t in top
            ],
        }

    if do_enrich:
        ecfg = EnrichmentConfig(enrich_all=args.enrich_all,
                                enrich_none=args.enrich_none)
        if args.enrich_model:
            ecfg.llm.model_name = args.enrich_model
        if args.enrich_timeout:
            ecfg.llm.timeout_seconds = args.enrich_timeout
        if args.enrich_cache:
            ecfg.cache_path = args.enrich_cache
        elayer = EnrichmentLayer(ecfg)
        records = elayer.enrich(templates)
        by_status = Counter(r.status.value for r in records)
        enriched = [r for r in records
                    if r.status.value in ("ok", "cached")]
        out["enrichment"] = {
            "model": ecfg.llm.model_name,
            "prompt_version": ecfg.prompt_version,
            "total_records": len(records),
            "by_status": dict(by_status),
            "by_category": dict(Counter(
                r.semantic_category.value for r in enriched)),
            "audit": elayer.audit,
            "sample": [
                {"id": r.template_id, "severity": r.confirmed_severity,
                 "category": r.semantic_category.value,
                 "root_cause_indicator": r.is_root_cause_indicator,
                 "description": r.description}
                for r in enriched[:args.top]
            ],
        }

    if do_analyze:
        from datetime import datetime

        by_id = {t.template_id: t for t in templates}
        ok = [r for r in records
              if r.status in (EnrichmentStatus.OK, EnrichmentStatus.CACHED)]
        # Stand-in seeder (the agent loop's real job, §3.1). Priority order
        # so the --analyze-max cap keeps the most important targets.
        fatal, cascade, errs = [], [], []
        for r in ok:
            t = by_id.get(r.template_id)
            if r.confirmed_severity == "FATAL":
                fatal.append(Target(kind=FindingKind.FATAL_EVENT,
                                    primary_template_id=r.template_id))
            elif r.is_root_cause_indicator:
                cascade.append(Target(
                    kind=FindingKind.ERROR_CASCADE,
                    primary_template_id=r.template_id,
                    line_no=t.first_line if t else None))
            elif r.confirmed_severity == "ERROR":
                errs.append(Target(kind=FindingKind.GENERIC_ISSUE,
                                   primary_template_id=r.template_id))
        seeds = (fatal + cascade + errs)[:args.analyze_max]
        if fp.summary().get("likely_crashed"):
            seeds.insert(0, Target(kind=FindingKind.MISSING_COMPLETION))

        mem = InMemoryEpisodicMemory(
            retained, templates, records, file_path=args.logfile,
            tool=(retained[0].tool if retained else ""),
            analyzed_at=datetime.now())
        acfg = AnalysisConfig()
        acfg.debug = args.analyze_debug is not None
        if args.enrich_model:
            acfg.llm.model_name = args.enrich_model
        if args.enrich_timeout:
            acfg.llm.timeout_seconds = args.enrich_timeout
        alayer = AnalysisLayer(mem, InMemoryKnowledgeBase([]), acfg)
        results = alayer.analyze_all(seeds)

        stats = ReportStats(
            total_templates=len(templates),
            templates_enriched=len(ok),
            templates_skipped_by_triage=sum(
                1 for r in records
                if r.status is EnrichmentStatus.SKIPPED),
            llm_calls=alayer.llm_calls)
        report_md = alayer.report(results, stats)
        report_path = args.analyze_report or f"{args.logfile}.report.md"
        with open(report_path, "w") as fh:
            fh.write(report_md)

        by_status = Counter(r.status.value for r in results)
        out["analysis"] = {
            "model": acfg.llm.model_name,
            "prompt_version": acfg.prompt_version,
            "seeds": len(seeds),
            "results": len(results),
            "by_status": dict(by_status),
            "halted": alayer.halted,
            "report_path": report_path,
            "audit": alayer.audit[-40:],
        }
        if acfg.debug:
            from .analysis import render_debug
            debug_path = args.analyze_debug or f"{args.logfile}.debug.md"
            with open(debug_path, "w") as fh:
                fh.write(render_debug(alayer.debug))
            out["analysis"]["debug_path"] = debug_path
            out["analysis"]["debug_targets"] = len(alayer.debug)

    json.dump(out, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
