"""Unified Stage 0 CLI entrypoint for ALPHA SCALPER V2.1 (Read-Only / Research).

All command handlers use lazy imports so `python main.py --help` runs instantly
even while sibling ingestion/storage modules are under parallel development.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _cmd_init_db(args: argparse.Namespace) -> int:
    from scripts.initialize_db import run_initialize_db

    return run_initialize_db(dry_run=args.dry_run, migrations_dir=args.migrations_dir)


def _cmd_check(args: argparse.Namespace) -> int:
    from scripts.check_connections import run_check_connections

    return run_check_connections(healthcheck_only=args.healthcheck_only, mock=args.mock)


def _cmd_collect(args: argparse.Namespace) -> int:
    from scripts.start_collector import run_start_collector

    return run_start_collector(mode=args.mode, duration_s=args.duration_s, pid_file=args.pid_file)


def _cmd_stop(args: argparse.Namespace) -> int:
    from scripts.stop_collector import run_stop_collector

    return run_stop_collector(wait_s=args.wait_s, pid_file=args.pid_file)


def _cmd_import_legacy(args: argparse.Namespace) -> int:
    from config.settings import get_settings, mask_sensitive_text
    from data.legacy_import import import_legacy_exports

    settings = get_settings()
    index_url = args.index_url or settings.LEGACY_IMPORT_CONFIG.export_index_url
    unpack_dir = args.unpack_dir or settings.LEGACY_IMPORT_CONFIG.unpack_root_dir
    try:
        res = import_legacy_exports(
            path=args.path,
            parquet_out=args.parquet_out,
            index_url=index_url,
            unpack_dir=unpack_dir,
            dry_run=args.dry_run,
        )
        print(json.dumps({"status": "OK", "result": res}, indent=2, default=str))
        return 0
    except Exception as exc:
        print(
            json.dumps({"status": "IMPORT_FAILED", "error": mask_sensitive_text(str(exc))}, indent=2),
            file=sys.stderr,
        )
        return 1


def _cmd_research(args: argparse.Namespace) -> int:
    from scripts.run_research import run_research_cli

    return run_research_cli(
        synthetic=args.synthetic,
        parquet_dir=args.parquet_dir,
        from_db=args.db,
        quotes_path=args.quotes_path,
        forensics_summary=args.forensics_summary,
        pumpportal_migrations=args.pumpportal_migrations,
        dataset_mode=args.dataset_mode,
        output_dir=args.output_dir,
    )


def _cmd_export(args: argparse.Namespace) -> int:
    from scripts.export_research import run_export_cli

    return run_export_cli(research_dir=args.research_dir, export_dir=args.export_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="alpha-scalper",
        description="ALPHA SCALPER V2.1 — Stage 0 Market Data Foundation & Quant Research CLI (Read-Only)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-db", help="Run or dry-run validate PostgreSQL/TimescaleDB migrations.")
    p_init.add_argument("--dry-run", action="store_true")
    p_init.add_argument("--migrations-dir", type=Path, default=None)
    p_init.set_defaults(func=_cmd_init_db)

    p_chk = sub.add_parser("check", help="Verify Stage 0 locks, spool writability, and DB/Redis connectivity.")
    p_chk.add_argument("--healthcheck-only", action="store_true")
    p_chk.add_argument("--mock", action="store_true")
    p_chk.set_defaults(func=_cmd_check)

    p_col = sub.add_parser("collect", help="Start Stage 0 collector in MOCK or LIVE_COLLECT mode.")
    p_col.add_argument("--mode", choices=["MOCK", "LIVE_COLLECT"], default=None)
    p_col.add_argument("--duration-s", type=float, default=None)
    p_col.add_argument("--pid-file", type=Path, default=None)
    p_col.set_defaults(func=_cmd_collect)

    p_stop = sub.add_parser("stop", help="Gracefully stop collector and flush unacked spool.")
    p_stop.add_argument("--wait-s", type=float, default=10.0)
    p_stop.add_argument("--pid-file", type=Path, default=None)
    p_stop.set_defaults(func=_cmd_stop)

    p_imp = sub.add_parser("import-legacy", help="Import historical legacy exports with BACKFILL semantics.")
    p_imp.add_argument("--path", type=Path, default=None, help="Path to .tar.gz archive or unpacked dir.")
    p_imp.add_argument("--parquet-out", type=Path, default=None, help="Directory to write Parquet tables.")
    p_imp.add_argument("--index-url", type=str, default=None)
    p_imp.add_argument("--unpack-dir", type=Path, default=None)
    p_imp.add_argument("--dry-run", action="store_true")
    p_imp.set_defaults(func=_cmd_import_legacy)

    p_res = sub.add_parser("research", help="Run Polars + DuckDB Stage 0 quant research pipeline.")
    src = p_res.add_mutually_exclusive_group(required=True)
    src.add_argument("--synthetic", action="store_true")
    src.add_argument("--parquet-dir", type=Path, default=None)
    src.add_argument("--db", action="store_true")
    p_res.add_argument("--quotes-path", type=Path, default=None)
    p_res.add_argument("--forensics-summary", type=Path, default=None)
    p_res.add_argument("--pumpportal-migrations", type=Path, default=None)
    p_res.add_argument("--dataset-mode", choices=["LIVE", "BACKFILL", "MOCK"], default=None)
    p_res.add_argument("--output-dir", type=Path, default=None)
    p_res.set_defaults(func=_cmd_research)

    p_exp = sub.add_parser("export", help="Export research artifacts to DuckDB + Parquet bundle.")
    p_exp.add_argument("--research-dir", type=Path, default=None)
    p_exp.add_argument("--export-dir", type=Path, default=None)
    p_exp.set_defaults(func=_cmd_export)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
