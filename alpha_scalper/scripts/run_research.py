"""Run Stage 0 Polars + DuckDB Quant Research Pipeline (synthetic, Parquet, or DB)."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from config.settings import get_settings, mask_sensitive_text
from data.models import DataQualityFlag, IngestMode, MarketState, MarketType, SwapSide
from research.market_coverage_report import ReferenceCoverageCounts, load_reference_counts
from research.outcome_labels import JupiterImpactModel
from research.pattern_discovery import build_default_candidates, run_research_pipeline


def generate_synthetic_research_dataset(
    *,
    n_mints: int = 45,
    seed: int = 42,
) -> dict[str, pl.DataFrame]:
    """Generate deterministic multi-regime synthetic market dataset for pipeline validation."""
    rng = np.random.default_rng(seed)
    base_time = datetime(2026, 12, 5, 0, 0, 0, tzinfo=UTC)

    swap_rows: list[dict[str, Any]] = []
    reserve_rows: list[dict[str, Any]] = []
    token_rows: list[dict[str, Any]] = []
    lifecycle_rows: list[dict[str, Any]] = []
    gap_rows: list[dict[str, Any]] = []

    archetypes = ("pump_big", "pump_mid", "failed_breakout", "dump", "stagnation", "liq_loss")

    for i in range(n_mints):
        mint = f"SynthMint{i:03d}1111111111111111111111111111111"
        archetype = archetypes[i % len(archetypes)]
        is_non_std = (i % 15 == 14)
        migrates = (i % 3 == 0) and not is_non_std
        t_launch = base_time + timedelta(minutes=i * 12)
        incomplete_mint = (i % 10 == 9)

        token_rows.append(
            {
                "mint": mint,
                "created_at_chain": t_launch,
                "first_seen_recv": t_launch + timedelta(milliseconds=350),
                "current_market_state": MarketState.GRADUATED.value if migrates else MarketState.BONDING_CURVE.value,
                "is_non_standard_curve": is_non_std,
            }
        )

        # Simulate ~45 min of Bonding Curve swaps (~90 swaps per token)
        bc_regime = (
            MarketType.PUMP_NON_STANDARD_CURVE.value
            if is_non_std
            else MarketType.PUMP_BONDING_CURVE.value
        )
        price = 0.00001
        sol_res = 30.0
        for step in range(90):
            dt_s = step * 30.0 + float(rng.uniform(0.5, 5.0))
            ts_c = t_launch + timedelta(seconds=dt_s)
            ts_r = ts_c + timedelta(milliseconds=int(rng.integers(150, 450)))

            # Shape post-20m price dynamics per archetype so all 9 cohorts appear
            if step < 40:
                drift = float(rng.normal(0.003, 0.015))
                side = SwapSide.BUY.value if rng.random() < 0.56 else SwapSide.SELL.value
            elif archetype == "pump_big":
                drift = 0.045 if step < 70 else float(rng.normal(0.01, 0.02))
                side = SwapSide.BUY.value if step < 70 else SwapSide.SELL.value
            elif archetype == "pump_mid":
                drift = 0.028 if step < 65 else float(rng.normal(0.0, 0.015))
                side = SwapSide.BUY.value if step < 65 else SwapSide.SELL.value
            elif archetype == "failed_breakout":
                drift = 0.032 if step < 52 else -0.028
                side = SwapSide.BUY.value if step < 52 else SwapSide.SELL.value
            elif archetype == "dump":
                drift = -0.025
                side = SwapSide.SELL.value
            elif archetype == "liq_loss":
                drift = -0.035 if step > 55 else 0.005
                side = SwapSide.SELL.value if step > 55 else SwapSide.BUY.value
            else:
                drift = float(rng.normal(0.0, 0.004))
                side = SwapSide.BUY.value if rng.random() < 0.5 else SwapSide.SELL.value

            price = max(1e-9, price * math.exp(drift))
            sol_amt = float(rng.uniform(0.05, 0.8))
            if archetype == "liq_loss" and step > 55:
                sol_res = max(2.0, sol_res * 0.85)
            else:
                sol_res = max(5.0, sol_res + (sol_amt if side == SwapSide.BUY.value else -0.8 * sol_amt))

            prog = min(99.5, 10.0 + step * 0.9) if i % 7 != 0 else min(18.0, 4.0 + step * 0.14)
            dq = (
                DataQualityFlag.LOG_TRUNCATED.value
                if (incomplete_mint and 35 <= step <= 45)
                else DataQualityFlag.CLEAN.value
            )

            swap_rows.append(
                {
                    "mint": mint,
                    "market_id": f"{mint}:{bc_regime}",
                    "market_type": bc_regime,
                    "price": price,
                    "sol_equivalent_ui": sol_amt,
                    "side": side,
                    "trader": f"Trader{int(rng.integers(1, 25))}",
                    "trader_api": None,
                    "lp_fee_bps": None,
                    "protocol_fee_bps": None,
                    "ts_chain": ts_c,
                    "ts_recv": ts_r,
                    "availability_ts": ts_r,
                    "slot": 300_000_000 + i * 500 + step * 2,
                    "ingest_mode": IngestMode.LIVE.value,
                    "data_quality": dq,
                }
            )
            reserve_rows.append(
                {
                    "mint": mint,
                    "market_id": f"{mint}:{bc_regime}",
                    "market_type": bc_regime,
                    "ts_chain": ts_c,
                    "ts_recv": ts_r,
                    "availability_ts": ts_r,
                    "virtual_sol_reserves": int(sol_res * 1e9),
                    "real_sol_reserves": int(max(0.0, sol_res - 5.0) * 1e9),
                    "bonding_curve_progress_pct": prog,
                    "is_non_standard_curve": is_non_std,
                }
            )

        if migrates:
            mig_ts = t_launch + timedelta(minutes=22)
            lifecycle_rows.append(
                {
                    "mint": mint,
                    "old_state": MarketState.BONDING_CURVE.value,
                    "new_state": MarketState.GRADUATED.value,
                    "ts_chain": mig_ts,
                    "ts_recv": mig_ts + timedelta(milliseconds=250),
                    "ingest_mode": IngestMode.LIVE.value,
                }
            )
            ps_price = price
            ps_res = 85.0
            for step in range(60):
                ts_c = mig_ts + timedelta(seconds=step * 30.0 + 10.0)
                ts_r = ts_c + timedelta(milliseconds=200)
                drift = 0.02 if (i % 2 == 0 and step < 25) else float(rng.normal(-0.005, 0.018))
                ps_price = max(1e-9, ps_price * math.exp(drift))
                sol_amt = float(rng.uniform(0.1, 1.5))
                side = SwapSide.BUY.value if drift >= 0 else SwapSide.SELL.value
                ps_res = max(15.0, ps_res + (sol_amt if side == SwapSide.BUY.value else -0.7 * sol_amt))
                swap_rows.append(
                    {
                        "mint": mint,
                        "market_id": f"{mint}:{MarketType.PUMPSWAP_AMM.value}",
                        "market_type": MarketType.PUMPSWAP_AMM.value,
                        "price": ps_price,
                        "sol_equivalent_ui": sol_amt,
                        "side": side,
                        "trader": f"AmmTrader{int(rng.integers(1, 30))}",
                        "trader_api": None,
                        "lp_fee_bps": 20,
                        "protocol_fee_bps": 5,
                        "ts_chain": ts_c,
                        "ts_recv": ts_r,
                        "availability_ts": ts_r,
                        "slot": 300_000_000 + i * 500 + 250 + step * 2,
                        "ingest_mode": IngestMode.LIVE.value,
                        "data_quality": DataQualityFlag.CLEAN.value,
                    }
                )
                reserve_rows.append(
                    {
                        "mint": mint,
                        "market_id": f"{mint}:{MarketType.PUMPSWAP_AMM.value}",
                        "market_type": MarketType.PUMPSWAP_AMM.value,
                        "ts_chain": ts_c,
                        "ts_recv": ts_r,
                        "availability_ts": ts_r,
                        "virtual_sol_reserves": int(ps_res * 1e9),
                        "real_sol_reserves": int(ps_res * 1e9),
                        "bonding_curve_progress_pct": 100.0,
                        "is_non_standard_curve": False,
                    }
                )

    gap_rows.append(
        {
            "gap_id": "synth-gap-1",
            "provider": "helius",
            "start_slot": 300_004_000,
            "end_slot": 300_004_012,
            "recovery_status": "RECOVERED",
        }
    )

    return {
        "swaps": pl.DataFrame(swap_rows),
        "reserves": pl.DataFrame(reserve_rows),
        "tokens": pl.DataFrame(token_rows),
        "lifecycle": pl.DataFrame(lifecycle_rows),
        "gaps": pl.DataFrame(gap_rows),
    }


async def _load_from_postgres_async(dsn: str, timeout_s: float) -> dict[str, pl.DataFrame]:
    import asyncpg

    conn = await asyncpg.connect(dsn=dsn, timeout=timeout_s)
    try:
        swaps = await conn.fetch("SELECT * FROM swap_events ORDER BY ts_recv ASC")
        reserves = await conn.fetch("SELECT * FROM reserve_snapshots ORDER BY ts_recv ASC")
        tokens = await conn.fetch("SELECT * FROM tokens")
        lifecycle = await conn.fetch("SELECT * FROM market_lifecycle_events ORDER BY ts_recv ASC")
        gaps = await conn.fetch("SELECT * FROM coverage_gaps")
        return {
            "swaps": pl.DataFrame([dict(r) for r in swaps], infer_schema_length=None),
            "reserves": pl.DataFrame([dict(r) for r in reserves], infer_schema_length=None),
            "tokens": pl.DataFrame([dict(r) for r in tokens], infer_schema_length=None),
            "lifecycle": pl.DataFrame([dict(r) for r in lifecycle], infer_schema_length=None),
            "gaps": pl.DataFrame([dict(r) for r in gaps], infer_schema_length=None),
        }
    finally:
        await conn.close()


def _load_optional_parquet(directory: Path, name: str) -> pl.DataFrame:
    fp = directory / f"{name}.parquet"
    return pl.read_parquet(fp) if fp.exists() else pl.DataFrame()


def run_research_cli(
    *,
    synthetic: bool = False,
    parquet_dir: Path | None = None,
    from_db: bool = False,
    quotes_path: Path | None = None,
    forensics_summary: Path | None = None,
    pumpportal_migrations: Path | None = None,
    dataset_mode: str | None = None,
    output_dir: Path | None = None,
) -> int:
    """Execute the Stage 0 research pipeline and report output artifact paths."""
    settings = get_settings()
    cfg = settings.RESEARCH_CONFIG

    if synthetic:
        bundle = generate_synthetic_research_dataset(seed=cfg.random_seed)
        eff_mode = dataset_mode or "MOCK"
        refs = ReferenceCoverageCounts(
            reference_launches_count=45,
            reference_migrations_count=15,
        )
    elif parquet_dir is not None:
        swaps_fp = parquet_dir / "swaps.parquet"
        if not swaps_fp.exists():
            raise FileNotFoundError(f"Missing swaps.parquet in {parquet_dir}")
        bundle = {
            "swaps": pl.read_parquet(swaps_fp),
            "reserves": _load_optional_parquet(parquet_dir, "reserves"),
            "tokens": _load_optional_parquet(parquet_dir, "tokens"),
            "lifecycle": _load_optional_parquet(parquet_dir, "lifecycle"),
            "gaps": _load_optional_parquet(parquet_dir, "gaps"),
        }
        eff_mode = dataset_mode or "LIVE"
        refs = load_reference_counts(
            forensics_summary_path=forensics_summary,
            pumpportal_migrations_path=pumpportal_migrations,
        )
    elif from_db:
        bundle = asyncio.run(
            _load_from_postgres_async(
                settings.DATABASE_CONFIG.dsn(),
                settings.DATABASE_CONFIG.command_timeout_s,
            )
        )
        eff_mode = dataset_mode or "LIVE"
        refs = load_reference_counts(
            forensics_summary_path=forensics_summary,
            pumpportal_migrations_path=pumpportal_migrations,
        )
    else:
        raise ValueError("Specify one of --synthetic, --parquet-dir, or --db.")

    jup_model = JupiterImpactModel.from_quotes_jsonl(quotes_path) if quotes_path else None
    candidates_df = build_default_candidates(bundle["swaps"], dataset_mode=eff_mode)

    artifacts = run_research_pipeline(
        swaps_df=bundle["swaps"],
        candidates_df=candidates_df,
        reserves_df=bundle["reserves"] if not bundle["reserves"].is_empty() else None,
        tokens_df=bundle["tokens"] if not bundle["tokens"].is_empty() else None,
        lifecycle_df=bundle["lifecycle"] if not bundle["lifecycle"].is_empty() else None,
        gaps_df=bundle["gaps"] if not bundle["gaps"].is_empty() else None,
        reference_counts=refs,
        jupiter_model=jup_model,
        config=cfg,
        lifecycle_config=settings.LIFECYCLE_CONFIG,
        dataset_mode=eff_mode,
        output_dir=output_dir or cfg.output_dir,
    )

    print(
        json.dumps(
            {
                "status": "OK",
                "dataset_mode": artifacts.dataset_mode,
                "dataset_warning": artifacts.dataset_warning,
                "total_candidates": artifacts.total_candidates,
                "valid_episodes": artifacts.valid_episodes,
                "excluded_incomplete_pct": round(artifacts.excluded_incomplete_pct, 4),
                "artifacts": {
                    "cohort_stats": str(artifacts.cohort_stats_path),
                    "features_dataset": str(artifacts.features_dataset_path),
                    "outcome_labels": str(artifacts.outcome_labels_path),
                    "pattern_report": str(artifacts.pattern_report_path),
                    "coverage_report": str(artifacts.coverage_report_path),
                    "research_summary": str(artifacts.research_summary_path),
                },
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Stage 0 Quant Research Pipeline.")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--synthetic", action="store_true", help="Run on synthetic validation dataset.")
    src.add_argument("--parquet-dir", type=Path, default=None, help="Directory with swaps.parquet etc.")
    src.add_argument("--db", action="store_true", help="Load market events from PostgreSQL.")
    parser.add_argument("--quotes-path", type=Path, default=None, help="Optional quotes.jsonl for impact model.")
    parser.add_argument("--forensics-summary", type=Path, default=None, help="Optional forensics_summary.json.")
    parser.add_argument("--pumpportal-migrations", type=Path, default=None, help="Optional migrations reference.")
    parser.add_argument("--dataset-mode", choices=["LIVE", "BACKFILL", "MOCK"], default=None)
    parser.add_argument("--output-dir", type=Path, default=None, help="Override RESEARCH_CONFIG.output_dir.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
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
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "error": mask_sensitive_text(str(exc))}, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
