"""Clean Parquet and DuckDB dataset exporter for Stage 0 research outputs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import polars as pl

from config.settings import ResearchConfig


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Result metadata of a research dataset export."""

    export_dir: Path
    duckdb_path: Path
    manifest_path: Path
    exported_tables: dict[str, int]


def export_research_bundle(
    *,
    research_dir: Path | None = None,
    export_dir: Path | None = None,
    config: ResearchConfig | None = None,
) -> ExportResult:
    """Export research Parquet/CSV artifacts into clean Parquet + DuckDB bundle."""
    cfg = config or ResearchConfig()
    src_dir = research_dir or cfg.output_dir
    dst_dir = export_dir or cfg.export_dir
    dst_dir.mkdir(parents=True, exist_ok=True)

    duckdb_path = dst_dir / "research_bundle.duckdb"
    if duckdb_path.exists():
        duckdb_path.unlink()

    exported_tables: dict[str, int] = {}
    con = duckdb.connect(str(duckdb_path))
    try:
        parquet_names = (
            "cohort_stats.parquet",
            "features_dataset.parquet",
            "outcome_labels.parquet",
        )
        for fname in parquet_names:
            src_fp = src_dir / fname
            if not src_fp.exists():
                continue
            df = pl.read_parquet(src_fp)
            dst_fp = dst_dir / fname
            df.write_parquet(dst_fp)
            tbl = fname.removesuffix(".parquet")
            escaped = str(dst_fp).replace("'", "''")
            con.execute(f"CREATE TABLE {tbl} AS SELECT * FROM read_parquet('{escaped}')")
            exported_tables[tbl] = int(df.height)

        csv_names = ("pattern_report.csv", "coverage_report.csv")
        for fname in csv_names:
            src_fp = src_dir / fname
            if not src_fp.exists():
                continue
            df = pl.read_csv(src_fp)
            dst_parquet = dst_dir / fname.replace(".csv", ".parquet")
            df.write_parquet(dst_parquet)
            (dst_dir / fname).write_text(src_fp.read_text(encoding="utf-8"), encoding="utf-8")
            tbl = fname.removesuffix(".csv")
            escaped = str(dst_parquet).replace("'", "''")
            con.execute(f"CREATE TABLE {tbl} AS SELECT * FROM read_parquet('{escaped}')")
            exported_tables[tbl] = int(df.height)
    finally:
        con.close()

    manifest: dict[str, Any] = {
        "stage": 0,
        "exported_at_utc": datetime.now(UTC).isoformat(),
        "source_dir": str(src_dir),
        "duckdb_bundle": str(duckdb_path),
        "tables": exported_tables,
    }
    manifest_path = dst_dir / "export_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    return ExportResult(
        export_dir=dst_dir,
        duckdb_path=duckdb_path,
        manifest_path=manifest_path,
        exported_tables=exported_tables,
    )
