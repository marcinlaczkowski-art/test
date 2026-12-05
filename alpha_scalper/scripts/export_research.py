"""Export Stage 0 research outputs into clean DuckDB & Parquet bundles."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from config.settings import get_settings
from research.export_dataset import export_research_bundle


def run_export_cli(
    *,
    research_dir: Path | None = None,
    export_dir: Path | None = None,
) -> int:
    """Export research artifacts to `data_store/exports/`."""
    settings = get_settings()
    res = export_research_bundle(
        research_dir=research_dir,
        export_dir=export_dir,
        config=settings.RESEARCH_CONFIG,
    )
    print(
        json.dumps(
            {
                "status": "OK",
                "export_dir": str(res.export_dir),
                "duckdb_path": str(res.duckdb_path),
                "manifest_path": str(res.manifest_path),
                "exported_tables": res.exported_tables,
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Export Stage 0 research datasets to DuckDB + Parquet.")
    parser.add_argument("--research-dir", type=Path, default=None, help="Override RESEARCH_CONFIG.output_dir.")
    parser.add_argument("--export-dir", type=Path, default=None, help="Override RESEARCH_CONFIG.export_dir.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_export_cli(research_dir=args.research_dir, export_dir=args.export_dir)


if __name__ == "__main__":
    raise SystemExit(main())
