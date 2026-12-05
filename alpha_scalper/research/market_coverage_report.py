"""Market coverage, slot-gap, and data-quality reporting (Section 13.8 & 1A).

Compares observed launches & migrations against external reference counts
(`forensics_summary.json` launches count and PumpPortal migrations count),
tracks missing/gapped slots and `LOG_TRUNCATED` counts, and produces `coverage_report.csv`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import polars as pl

from data.models import DataQualityFlag, IngestMode, MarketState, MarketType
from research.outcome_labels import duckdb_fetch_one


@dataclass(frozen=True, slots=True)
class ReferenceCoverageCounts:
    """External reference counts for launch & migration coverage reconciliation."""

    reference_launches_count: int | None = None
    reference_migrations_count: int | None = None
    forensics_source: str | None = None
    migrations_source: str | None = None


def load_reference_counts(
    *,
    forensics_summary_path: Path | None = None,
    pumpportal_migrations_path: Path | None = None,
) -> ReferenceCoverageCounts:
    """Load external reference launch and migration counts if files exist."""
    ref_launches: int | None = None
    forensics_src: str | None = None
    if forensics_summary_path is not None and forensics_summary_path.exists():
        try:
            payload = json.loads(forensics_summary_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                if isinstance(payload.get("launches"), list):
                    ref_launches = len(payload["launches"])
                elif isinstance(payload.get("launches_count"), int):
                    ref_launches = int(payload["launches_count"])
                forensics_src = str(forensics_summary_path)
        except (OSError, ValueError):
            pass

    ref_migrations: int | None = None
    mig_src: str | None = None
    if pumpportal_migrations_path is not None and pumpportal_migrations_path.exists():
        try:
            if pumpportal_migrations_path.is_file():
                if pumpportal_migrations_path.suffix == ".json":
                    mdata = json.loads(pumpportal_migrations_path.read_text(encoding="utf-8"))
                    if isinstance(mdata, list):
                        ref_migrations = len(mdata)
                    elif isinstance(mdata, dict):
                        if isinstance(mdata.get("migrations"), list):
                            ref_migrations = len(mdata["migrations"])
                        elif isinstance(mdata.get("count"), int):
                            ref_migrations = int(mdata["count"])
                else:
                    lines = [
                        ln
                        for ln in pumpportal_migrations_path.read_text(encoding="utf-8").splitlines()
                        if ln.strip()
                    ]
                    ref_migrations = len(lines)
                mig_src = str(pumpportal_migrations_path)
            elif pumpportal_migrations_path.is_dir():
                total = 0
                for fp in sorted(pumpportal_migrations_path.rglob("*.jsonl")):
                    total += sum(1 for ln in fp.read_text(encoding="utf-8").splitlines() if ln.strip())
                ref_migrations = total
                mig_src = str(pumpportal_migrations_path)
        except (OSError, ValueError):
            pass

    return ReferenceCoverageCounts(
        reference_launches_count=ref_launches,
        reference_migrations_count=ref_migrations,
        forensics_source=forensics_src,
        migrations_source=mig_src,
    )


def build_coverage_report(
    *,
    swaps_df: pl.DataFrame,
    tokens_df: pl.DataFrame | None = None,
    lifecycle_df: pl.DataFrame | None = None,
    gaps_df: pl.DataFrame | None = None,
    reference_counts: ReferenceCoverageCounts | None = None,
) -> tuple[pl.DataFrame, dict[str, Any]]:
    """Compute comprehensive market coverage, slot gaps, and data quality metrics."""
    refs = reference_counts or ReferenceCoverageCounts()

    observed_swaps = int(swaps_df.height) if not swaps_df.is_empty() else 0
    observed_mints_from_swaps = (
        int(swaps_df.get_column("mint").n_unique()) if not swaps_df.is_empty() and "mint" in swaps_df.columns else 0
    )
    observed_launches = (
        int(tokens_df.get_column("mint").n_unique())
        if tokens_df is not None and not tokens_df.is_empty() and "mint" in tokens_df.columns
        else observed_mints_from_swaps
    )

    migrated_mints: set[str] = set()
    if lifecycle_df is not None and not lifecycle_df.is_empty():
        mig_rows = lifecycle_df.filter(pl.col("new_state").cast(pl.Utf8) == MarketState.GRADUATED.value)
        migrated_mints.update(str(m) for m in mig_rows.get_column("mint").to_list())
    if not swaps_df.is_empty():
        regime_col = "market_regime" if "market_regime" in swaps_df.columns else "market_type"
        if regime_col in swaps_df.columns:
            ps_mints = (
                swaps_df.filter(pl.col(regime_col).cast(pl.Utf8) == MarketType.PUMPSWAP_AMM.value)
                .get_column("mint")
                .unique()
                .to_list()
            )
            migrated_mints.update(str(m) for m in ps_mints)
    observed_migrations = len(migrated_mints)

    launch_coverage_pct = (
        (100.0 * observed_launches / refs.reference_launches_count)
        if refs.reference_launches_count and refs.reference_launches_count > 0
        else None
    )
    migration_coverage_pct = (
        (100.0 * observed_migrations / refs.reference_migrations_count)
        if refs.reference_migrations_count and refs.reference_migrations_count > 0
        else None
    )

    log_truncated_count = 0
    gap_flagged_events = 0
    live_events = 0
    live_with_avail_ts = 0
    backfill_events = 0
    backfill_with_avail_ts = 0
    mock_events = 0
    curve_events = 0
    pumpswap_events = 0

    if not swaps_df.is_empty():
        cols = set(swaps_df.columns)
        dq_expr = "data_quality" if "data_quality" in cols else "'CLEAN'"
        im_expr = "ingest_mode" if "ingest_mode" in cols else "'LIVE'"
        av_expr = "availability_ts" if "availability_ts" in cols else "NULL"
        rg_expr = (
            "market_regime"
            if "market_regime" in cols
            else ("market_type" if "market_type" in cols else "'UNKNOWN'")
        )
        agg = duckdb_fetch_one(
            {"sw_tbl": swaps_df},
            f"""
            SELECT
                COUNT(*) FILTER (WHERE CAST({dq_expr} AS VARCHAR) = '{DataQualityFlag.LOG_TRUNCATED.value}') AS log_trunc,
                COUNT(*) FILTER (WHERE CAST({dq_expr} AS VARCHAR) IN (
                    '{DataQualityFlag.GAP_DETECTED.value}',
                    '{DataQualityFlag.GAP_PARTIAL.value}',
                    '{DataQualityFlag.INCOMPLETE.value}'
                )) AS gap_ev,
                COUNT(*) FILTER (WHERE CAST({im_expr} AS VARCHAR) = '{IngestMode.LIVE.value}') AS live_cnt,
                COUNT(*) FILTER (
                    WHERE CAST({im_expr} AS VARCHAR) = '{IngestMode.LIVE.value}' AND {av_expr} IS NOT NULL
                ) AS live_av,
                COUNT(*) FILTER (WHERE CAST({im_expr} AS VARCHAR) = '{IngestMode.BACKFILL.value}') AS bf_cnt,
                COUNT(*) FILTER (
                    WHERE CAST({im_expr} AS VARCHAR) = '{IngestMode.BACKFILL.value}' AND {av_expr} IS NOT NULL
                ) AS bf_av,
                COUNT(*) FILTER (WHERE CAST({im_expr} AS VARCHAR) = '{IngestMode.MOCK.value}') AS mock_cnt,
                COUNT(*) FILTER (WHERE CAST({rg_expr} AS VARCHAR) = '{MarketType.PUMP_BONDING_CURVE.value}') AS bc_cnt,
                COUNT(*) FILTER (WHERE CAST({rg_expr} AS VARCHAR) = '{MarketType.PUMPSWAP_AMM.value}') AS ps_cnt
            FROM sw_tbl
            """,
        )
        if agg:
            (
                log_truncated_count,
                gap_flagged_events,
                live_events,
                live_with_avail_ts,
                backfill_events,
                backfill_with_avail_ts,
                mock_events,
                curve_events,
                pumpswap_events,
            ) = [int(x or 0) for x in agg]

    gapped_slot_records = 0
    missing_slots_total = 0
    unrecoverable_gaps = 0
    if gaps_df is not None and not gaps_df.is_empty():
        gapped_slot_records = int(gaps_df.height)
        for row in gaps_df.iter_rows(named=True):
            s_slot = row.get("start_slot")
            e_slot = row.get("end_slot")
            if s_slot is not None and e_slot is not None and int(e_slot) >= int(s_slot):
                missing_slots_total += int(e_slot) - int(s_slot) + 1
            if str(row.get("recovery_status", "")) in ("UNRECOVERABLE", "PARTIAL", "GAP_DETECTED"):
                unrecoverable_gaps += 1

    # Also detect large slot jumps in swaps_df if `slot` is populated
    slot_span_observed: int | None = None
    min_slot: int | None = None
    max_slot: int | None = None
    if not swaps_df.is_empty() and "slot" in swaps_df.columns:
        non_null_slots = swaps_df.get_column("slot").drop_nulls()
        if len(non_null_slots) > 0:
            min_slot = int(non_null_slots.min())  # type: ignore[arg-type]
            max_slot = int(non_null_slots.max())  # type: ignore[arg-type]
            slot_span_observed = max_slot - min_slot + 1

    summary: dict[str, Any] = {
        "observed_swaps": observed_swaps,
        "observed_launches": observed_launches,
        "reference_launches_count": refs.reference_launches_count,
        "launch_coverage_pct": launch_coverage_pct,
        "observed_migrations": observed_migrations,
        "reference_migrations_count": refs.reference_migrations_count,
        "migration_coverage_pct": migration_coverage_pct,
        "gapped_slot_records": gapped_slot_records,
        "missing_slots_total": missing_slots_total,
        "unrecoverable_gaps": unrecoverable_gaps,
        "log_truncated_count": log_truncated_count,
        "gap_flagged_events": gap_flagged_events,
        "live_events": live_events,
        "live_availability_ts_pct": (100.0 * live_with_avail_ts / live_events) if live_events > 0 else None,
        "backfill_events": backfill_events,
        "backfill_availability_ts_violations": backfill_with_avail_ts,
        "mock_events": mock_events,
        "bonding_curve_events": curve_events,
        "pumpswap_amm_events": pumpswap_events,
        "min_slot": min_slot,
        "max_slot": max_slot,
        "slot_span_observed": slot_span_observed,
    }

    report_rows: list[dict[str, Any]] = [
        {"metric": k, "value": "" if v is None else str(v)} for k, v in summary.items()
    ]
    return pl.DataFrame(report_rows), summary
