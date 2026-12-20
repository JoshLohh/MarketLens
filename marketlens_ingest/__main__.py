"""Offline command-line entry point for newer-filing planning."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .sec import discovery_plan


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m marketlens_ingest")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan-discovery", help="describe an SEC metadata request without making it")
    plan.add_argument("--ticker", required=True, choices=("NBIS", "IREN", "ASTS"))
    plan.add_argument("--form", required=True, action="append", dest="forms")
    plan.add_argument("--from-date", required=True)
    plan.add_argument("--to-date", required=True)
    check = commands.add_parser("resource-check", help="measure the cached local encoder using synthetic HTML")
    experiment = Path(__file__).resolve().parent.parent / "evaluation" / "filing_corpus"
    model_root = experiment / "local" / "retrieval_experiments" / "hybrid-dev-v1"
    smoke = commands.add_parser("query-smoke-check",
                                help="check real cached query encoding on fixed fictional input")
    preflight = commands.add_parser("filing-preflight", help="plan one supplied offline filing without vector inference")
    retrieval = commands.add_parser("filing-retrieval-check", help="compare keyword/hybrid evidence for one supplied offline filing")
    for subparser in (preflight, retrieval):
        subparser.add_argument("--filing", type=Path, required=True)
        subparser.add_argument("--metadata", type=Path, required=True)
        subparser.add_argument("--selection", type=Path, required=True)
    retrieval.add_argument("--questions", type=Path, required=True)
    for subparser, windows in ((check, 64), (smoke, 16), (preflight, 16), (retrieval, 16)):
        subparser.add_argument("--python", type=Path, default=Path(sys.executable), dest="python_executable")
        subparser.add_argument("--model", type=Path, default=model_root / "model")
        subparser.add_argument("--artifacts", type=Path, default=model_root / "model-artifacts.json")
        subparser.add_argument("--requirements", type=Path, default=experiment / "requirements-embedding-experiment.txt")
        subparser.add_argument("--wall-seconds", type=int, default=120)
        subparser.add_argument("--cpu-seconds", type=int, default=60)
        subparser.add_argument("--max-rss-mib", type=int, default=2048)
        subparser.add_argument("--max-windows", type=int, default=windows)
    args = parser.parse_args(argv)
    try:
        if args.command == "plan-discovery":
            result = discovery_plan(args.ticker, args.forms, args.from_date, args.to_date)
        else:
            from .resource_check import ResourceLimits, run_resource_check
            limits = ResourceLimits(wall_seconds=args.wall_seconds, cpu_seconds=args.cpu_seconds,
                                    max_rss_bytes=args.max_rss_mib * 1024 ** 2, max_windows=args.max_windows)
            if args.command in ("filing-preflight", "filing-retrieval-check"):
                from .filing_check_run import run_filing_checkpoint
                result = run_filing_checkpoint("preflight" if args.command == "filing-preflight" else "retrieval",
                    args.python_executable, args.model, args.artifacts, args.requirements,
                    args.filing, args.metadata, args.selection, questions=getattr(args, "questions", None), limits=limits)
            elif args.command == "query-smoke-check":
                from .query_smoke import run_query_smoke
                result = run_query_smoke(args.python_executable, args.model, args.artifacts, args.requirements, limits)
            else:
                result = run_resource_check(args.python_executable, args.model, args.artifacts, args.requirements, limits)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if result.get("status") == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
