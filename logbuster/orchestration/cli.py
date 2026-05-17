"""The unified command surface — orchestration_design.md (CLI behind every
flag, §12) with §7.3 (`--json` schema_version stability) and §7.4 (session
cap / `clean --sessions`).

Subcommands:

* ``run <logfile>``      — the full §4 pipeline.
* ``continue <logfile>`` — resume a budget-exhausted/halted analyze from the
  persisted ``pending_targets`` (§7.1).
* ``clean --sessions``   — clear saved sessions (§7.4).

``--json`` prints the machine outcome; it **carries** ``schema_version``
(tied to the DB schema, Storage §8) so a CI consumer asserts on one version,
not an invented second scheme (§7.3). ``--set table.key=value`` is the
highest-precedence config source (§3.1), layered over the resolved files.
"""

from __future__ import annotations

import argparse
import json
import sys

from .config import ConfigError, load_config
from .oplog import OpLog
from .pipeline import Pipeline, PreflightError
from .sessions import clear_sessions, save_session


def _parse_scalar(s: str):
    """CLI values arrive as strings; the config layer type-checks against the
    field's default, so coerce the obvious scalars here (true/false, int,
    float) and leave the rest a string."""
    if s in ("true", "false"):
        return s == "true"
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return s


def _overrides(pairs: list[str] | None) -> dict:
    """``--set a.b.c=v`` → nested ``{a: {b: {c: v}}}`` (§3.1 CLI layer). The
    config applier recurses into sub-tables, so a dotted path Just Works and
    an unknown key still fails loud there (principle 6)."""
    out: dict = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise ConfigError(f"--set expects table.key=value, got {pair!r}")
        path, _, val = pair.partition("=")
        keys = [k for k in path.split(".") if k]
        if len(keys) < 2:
            raise ConfigError(
                f"--set key must be table.key (dotted), got {path!r}")
        node = out
        for k in keys[:-1]:
            node = node.setdefault(k, {})
        node[keys[-1]] = _parse_scalar(val)
    return out


def _common(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("logfile")
    sp.add_argument("--config", default=None,
                    help="explicit config file (replaces ./logagent.toml in "
                         "the §3.1 resolution order)")
    sp.add_argument("--set", action="append", metavar="T.K=V",
                    help="highest-precedence config override (repeatable)")
    sp.add_argument("--json", action="store_true",
                    help="machine output; carries schema_version (§7.3)")
    sp.add_argument("--allow-no-llm", action="store_true",
                    help="don't fail preflight if a model is unreachable; "
                         "layers degrade gracefully instead (§5.3)")
    sp.add_argument("--session", default=None,
                    help="stamp audit rows with this session id and save a "
                         "capped session manifest (§7.4)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="logbuster")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the full pipeline (§4)")
    _common(r)
    r.add_argument("--force", action="store_true",
                   help="recreate a colliding DB and bypass the finding "
                        "cache (G4 / §5.2)")
    r.add_argument("--no-vector", action="store_true",
                   help="skip the .vec sidecar; chat degrades (Retrieval §6.4)")
    r.add_argument("--stop-after", default="",
                   help="halt after a named phase (debugging, §4)")

    c = sub.add_parser("continue",
                       help="resume persisted analyze targets (§7.1)")
    _common(c)
    c.add_argument("--force", action="store_true")

    cl = sub.add_parser("clean", help="maintenance")
    cl.add_argument("--sessions", action="store_true",
                    help="clear all saved sessions (§7.4)")
    cl.add_argument("--config", default=None)

    args = ap.parse_args(argv)

    try:
        if args.cmd == "clean":
            cfg = load_config(explicit_path=args.config)
            if args.sessions:
                n = clear_sessions(cfg)
                print(f"cleared {n} session(s)")
                return 0
            print("nothing to do (try --sessions)")
            return 2

        cfg = load_config(_overrides(getattr(args, "set", None)),
                          explicit_path=args.config)
    except ConfigError as e:
        # Phase 0 / §2 principle 6: a bad config dies here, before work, with
        # an actionable message — not a stack trace.
        print(f"config error: {e}", file=sys.stderr)
        return 2

    oplog = OpLog(cfg.logging)
    pipe = Pipeline(
        args.logfile, cfg, oplog,
        force=getattr(args, "force", False),
        no_vector=getattr(args, "no_vector", False),
        stop_after=getattr(args, "stop_after", ""),
        continue_run=(args.cmd == "continue"),
        allow_no_llm=args.allow_no_llm,
        session_id=args.session)
    try:
        result = pipe.run()
    except PreflightError as e:
        print(f"preflight failed: {e}", file=sys.stderr)
        return 2

    if args.session:
        try:
            save_session(cfg, args.session, {
                "logfile": result.logfile,
                "schema_version": result.schema_version,
                "findings": result.findings,
                "pending_targets": result.pending_targets})
        except OSError as e:
            oplog.warn("session manifest not saved (%r)", e)

    if args.json:
        json.dump(result.to_json_dict(), sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
    else:
        _human(result)
    # A persisted remainder is a successful run that wants `continue`, not a
    # failure — exit 0 but say so.
    if result.pending_targets:
        print(f"\n{result.pending_targets} target(s) pending — "
              f"`logbuster continue {args.logfile}` to resume (§7.1)")
    return 0


def _human(r) -> None:
    print(f"logfile: {r.logfile}")
    print(f"schema_version: {r.schema_version}")
    for p in r.phases:
        print(f"  {p.name:<9} {p.status:<8} {p.detail}")
    print(f"events={r.parsed_events} templates={r.templates} "
          f"enriched={r.enriched} findings={r.findings} "
          f"cache_hits={r.finding_cache_hits}")
    if r.logfile_changed_midrun:
        print("WARNING: logfile changed during the run (§7.5) — "
              "results may be inconsistent; rerun with --force")
    if r.report_path:
        print(f"report: {r.report_path}")


if __name__ == "__main__":
    raise SystemExit(main())
