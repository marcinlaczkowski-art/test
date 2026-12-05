"""Mandatory Test 9 — Zero-Look-Ahead Research Engine, Outcome Labels & Regime Separation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from config.settings import ResearchConfig
from data.models import DataQualityFlag, IngestMode, MarketState, MarketType, SwapSide
from research.cohort_builder import assign_cohorts, build_cohort_stats, deduplicate_episodes
from research.outcome_labels import label_outcomes
from research.pattern_discovery import build_features_dataset, run_research_pipeline
from tests.conftest import make_pubkey


def _make_synthetic_research_frames() -> tuple[
    pl.DataFrame, pl.DataFrame, pl.DataFrame, pl.DataFrame, pl.DataFrame, datetime
]:
    """Create deterministic synthetic LIVE swaps, reserves, tokens, lifecycle & candidates."""
    base_t0 = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
    mint_pump = make_pubkey("res-pump-50")
    mint_dump = make_pubkey("res-dump")
    mint_ps = make_pubkey("res-pumpswap")
    mint_trunc = make_pubkey("res-truncated")

    swaps: list[dict[str, Any]] = []
    reserves: list[dict[str, Any]] = []

    def add_swap(
        mint: str,
        market_id: str,
        market_type: str,
        dt: datetime,
        price: float,
        sol_ui: float = 0.5,
        side: str = SwapSide.BUY.value,
        trader: str = "trader_1",
        dq: str = DataQualityFlag.CLEAN.value,
        lp_bps: int | None = 20,
        proto_bps: int | None = 5,
    ) -> None:
        swaps.append(
            {
                "mint": mint,
                "market_id": market_id,
                "market_type": market_type,
                "price": price,
                "price_in_sol": price,
                "sol_equivalent_ui": sol_ui,
                "quote_amount_ui": sol_ui,
                "side": side,
                "trader": trader,
                "trader_api": None,
                "lp_fee_bps": lp_bps,
                "protocol_fee_bps": proto_bps,
                "ts_chain": dt - timedelta(milliseconds=400),
                "ts_recv": dt,
                "availability_ts": dt,
                "ingest_mode": IngestMode.LIVE.value,
                "data_quality": dq,
            }
        )

    def add_reserve(
        mint: str,
        market_id: str,
        market_type: str,
        dt: datetime,
        sol_reserves_sol: float,
        progress_pct: float | None,
    ) -> None:
        lamports = int(sol_reserves_sol * 1e9)
        reserves.append(
            {
                "mint": mint,
                "market_id": market_id,
                "market_type": market_type,
                "ts_chain": dt - timedelta(milliseconds=400),
                "ts_recv": dt,
                "availability_ts": dt,
                "virtual_sol_reserves": lamports,
                "real_sol_reserves": lamports,
                "bonding_curve_progress_pct": progress_pct,
                "is_non_standard_curve": False,
            }
        )

    # Pre-t0 history (20m before t0 up to t0) for mint_pump, mint_dump, mint_ps, mint_trunc
    for i in range(20):
        ts = base_t0 - timedelta(minutes=20 - i)
        px = 0.00010 * (1.0 + 0.01 * i)
        add_swap(
            mint_pump,
            f"bc:{mint_pump}",
            MarketType.PUMP_BONDING_CURVE.value,
            ts,
            px,
            sol_ui=0.6 if i >= 15 else 0.2,
            trader=f"u_{i % 6}",
        )
        add_reserve(
            mint_pump,
            f"bc:{mint_pump}",
            MarketType.PUMP_BONDING_CURVE.value,
            ts,
            40.0 + 0.5 * i,
            35.0 + i,
        )

        add_swap(
            mint_dump,
            f"bc:{mint_dump}",
            MarketType.PUMP_BONDING_CURVE.value,
            ts,
            0.00020,
            sol_ui=0.3,
            side=SwapSide.SELL.value if i % 2 else SwapSide.BUY.value,
            trader=f"d_{i % 4}",
        )
        add_reserve(
            mint_dump,
            f"bc:{mint_dump}",
            MarketType.PUMP_BONDING_CURVE.value,
            ts,
            35.0,
            30.0,
        )

        add_swap(
            mint_ps,
            f"pumpswap:pool_{mint_ps[:8]}",
            MarketType.PUMPSWAP_AMM.value,
            ts,
            0.00050 * (1.0 + 0.005 * i),
            sol_ui=1.0,
            trader=f"p_{i % 5}",
        )
        add_reserve(
            mint_ps,
            f"pumpswap:pool_{mint_ps[:8]}",
            MarketType.PUMPSWAP_AMM.value,
            ts,
            120.0 + i,
            None,
        )

        # Truncated window token -> MUST be excluded by Fail-Closed policy
        add_swap(
            mint_trunc,
            f"bc:{mint_trunc}",
            MarketType.PUMP_BONDING_CURVE.value,
            ts,
            0.00010,
            dq=DataQualityFlag.LOG_TRUNCATED.value if i == 10 else DataQualityFlag.CLEAN.value,
        )

    # Inside (t0, t0 + 3s) delay window — MUST NEVER leak into entry_price!
    add_swap(
        mint_pump,
        f"bc:{mint_pump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=1),
        0.00050,
    )

    # Post-entry prices strictly >= t0 + 3s:
    # mint_pump: entry=0.00010, peak=0.00016 (+60% MFE -> pump_50=True), trough=0.00009 (-10% MAE), end=0.00015 (+50%)
    add_swap(
        mint_pump,
        f"bc:{mint_pump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=5),
        0.00010,
    )
    add_reserve(
        mint_pump,
        f"bc:{mint_pump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=5),
        50.0,
        55.0,
    )
    add_swap(
        mint_pump,
        f"bc:{mint_pump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=15),
        0.00009,
    )
    add_swap(
        mint_pump,
        f"bc:{mint_pump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=30),
        0.00016,
    )
    add_swap(
        mint_pump,
        f"bc:{mint_pump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=45),
        0.00015,
    )
    add_reserve(
        mint_pump,
        f"bc:{mint_pump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=45),
        60.0,
        62.0,
    )

    # mint_dump: entry=0.00020, trough=0.00011 (-45% MAE -> dump=True), end=0.00011
    add_swap(
        mint_dump,
        f"bc:{mint_dump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=5),
        0.00020,
    )
    add_reserve(
        mint_dump,
        f"bc:{mint_dump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=5),
        35.0,
        30.0,
    )
    add_swap(
        mint_dump,
        f"bc:{mint_dump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=40),
        0.00011,
    )
    add_reserve(
        mint_dump,
        f"bc:{mint_dump}",
        MarketType.PUMP_BONDING_CURVE.value,
        base_t0 + timedelta(seconds=40),
        20.0,
        20.0,
    )

    # mint_ps (PumpSwap AMM regime): entry=0.00050, end=0.00060 (+20% MTM)
    add_swap(
        mint_ps,
        f"pumpswap:pool_{mint_ps[:8]}",
        MarketType.PUMPSWAP_AMM.value,
        base_t0 + timedelta(seconds=5),
        0.00050,
    )
    add_reserve(
        mint_ps,
        f"pumpswap:pool_{mint_ps[:8]}",
        MarketType.PUMPSWAP_AMM.value,
        base_t0 + timedelta(seconds=5),
        140.0,
        None,
    )
    add_swap(
        mint_ps,
        f"pumpswap:pool_{mint_ps[:8]}",
        MarketType.PUMPSWAP_AMM.value,
        base_t0 + timedelta(seconds=45),
        0.00060,
    )
    add_reserve(
        mint_ps,
        f"pumpswap:pool_{mint_ps[:8]}",
        MarketType.PUMPSWAP_AMM.value,
        base_t0 + timedelta(seconds=45),
        150.0,
        None,
    )

    tokens_df = pl.DataFrame(
        [
            {
                "mint": mint_pump,
                "current_market_state": MarketState.BONDING_CURVE.value,
                "is_non_standard_curve": False,
            },
            {
                "mint": mint_dump,
                "current_market_state": MarketState.BONDING_CURVE.value,
                "is_non_standard_curve": False,
            },
            {
                "mint": mint_ps,
                "current_market_state": MarketState.GRADUATED.value,
                "is_non_standard_curve": False,
            },
            {
                "mint": mint_trunc,
                "current_market_state": MarketState.BONDING_CURVE.value,
                "is_non_standard_curve": False,
            },
        ]
    )
    lifecycle_df = pl.DataFrame(
        [
            {
                "mint": mint_ps,
                "new_state": MarketState.GRADUATED.value,
                "ts_chain": base_t0 - timedelta(minutes=25),
                "ts_recv": base_t0 - timedelta(minutes=25),
            }
        ]
    )
    candidates_df = pl.DataFrame(
        [
            {"mint": mint_pump, "market_regime": MarketType.PUMP_BONDING_CURVE.value, "t0": base_t0},
            {"mint": mint_dump, "market_regime": MarketType.PUMP_BONDING_CURVE.value, "t0": base_t0},
            {"mint": mint_ps, "market_regime": MarketType.PUMPSWAP_AMM.value, "t0": base_t0},
            {"mint": mint_trunc, "market_regime": MarketType.PUMP_BONDING_CURVE.value, "t0": base_t0},
        ]
    )

    return pl.DataFrame(swaps), reserves_df_from_list(reserves), tokens_df, lifecycle_df, candidates_df, base_t0


def reserves_df_from_list(rows: list[dict[str, Any]]) -> pl.DataFrame:
    return pl.DataFrame(rows)


def test_outcome_labels_mfe_mae_executable_vs_mtm_and_zero_lookahead() -> None:
    """Test 9a: Verify pump_50/dump labels, exact MFE/MAE, executable < MTM, and ZERO look-ahead bias."""
    swaps_df, reserves_df, _, lifecycle_df, candidates_df, base_t0 = _make_synthetic_research_frames()
    cfg = ResearchConfig(
        outcome_horizons_min=(1, 15),
        execution_delay_seconds=3.0,
        sim_trade_size_sol=Decimal("0.10"),
        network_plus_tip_fee_sol=Decimal("0.00011"),
        bootstrap_iterations=50,
    )

    labels = label_outcomes(
        swaps_df,
        candidates_df,
        config=cfg,
        reserves_df=reserves_df,
        lifecycle_df=lifecycle_df,
        dataset_mode="LIVE",
    )
    assert not labels.is_empty()

    pump_mint = make_pubkey("res-pump-50")
    dump_mint = make_pubkey("res-dump")
    ps_mint = make_pubkey("res-pumpswap")

    pump_1m = labels.filter(
        (pl.col("mint") == pump_mint) & (pl.col("horizon_min") == 1)
    ).to_dicts()[0]
    assert pump_1m["entry_price"] == pytest.approx(0.00010, rel=1e-9)
    assert pump_1m["mfe"] == pytest.approx(0.60, rel=1e-9)
    assert pump_1m["mae"] == pytest.approx(-0.10, rel=1e-9)
    assert pump_1m["ret_end"] == pytest.approx(0.50, rel=1e-9)
    assert pump_1m["pump_50"] is True
    assert pump_1m["pump_100"] is False
    assert pump_1m["dump"] is False
    assert pump_1m["fee_status"] == "VERIFIED_EVENT_FEE"
    assert pump_1m["impact_source"] == "CONSTANT_PRODUCT_RESERVES"
    assert pump_1m["executable_net_return"] < pump_1m["ret_end"]

    dump_1m = labels.filter(
        (pl.col("mint") == dump_mint) & (pl.col("horizon_min") == 1)
    ).to_dicts()[0]
    assert dump_1m["entry_price"] == pytest.approx(0.00020, rel=1e-9)
    assert dump_1m["mae"] == pytest.approx(-0.45, rel=1e-9)
    assert dump_1m["dump"] is True
    assert dump_1m["pump_50"] is False

    # Separate regimes preserved
    ps_1m = labels.filter(
        (pl.col("mint") == ps_mint) & (pl.col("horizon_min") == 1)
    ).to_dicts()[0]
    assert ps_1m["market_regime"] == MarketType.PUMPSWAP_AMM.value
    assert pump_1m["market_regime"] == MarketType.PUMP_BONDING_CURVE.value

    # ZERO LOOK-AHEAD CHECK 1: Mutating prices inside (t0, t0 + delay) does NOT change labels (Trap 1A.7.5)
    t0_s = base_t0.timestamp()
    mutated_delay_swaps = swaps_df.with_columns(
        pl.when(
            (pl.col("availability_ts").dt.epoch("us").cast(pl.Float64) / 1e6 > t0_s)
            & (pl.col("availability_ts").dt.epoch("us").cast(pl.Float64) / 1e6 < t0_s + 3.0)
        )
        .then(pl.col("price") * 999.0)
        .otherwise(pl.col("price"))
        .alias("price")
    )
    labels_after_delay_mutation = label_outcomes(
        mutated_delay_swaps,
        candidates_df,
        config=cfg,
        reserves_df=reserves_df,
        lifecycle_df=lifecycle_df,
        dataset_mode="LIVE",
    )
    assert labels.equals(labels_after_delay_mutation)

    # ZERO LOOK-AHEAD CHECK 2: Mutating all prices strictly AFTER t0 leaves all pre-t0 features identical!
    feat_orig, excl_pct = build_features_dataset(
        swaps_df, candidates_df, reserves_df=reserves_df, config=cfg, dataset_mode="LIVE"
    )
    assert excl_pct == pytest.approx(25.0, rel=1e-6)  # 1 of 4 (mint_trunc) excluded Fail-Closed!
    assert feat_orig.height == 3

    mutated_future_swaps = swaps_df.with_columns(
        pl.when(pl.col("availability_ts").dt.epoch("us").cast(pl.Float64) / 1e6 > t0_s)
        .then(pl.col("price") * 500.0)
        .otherwise(pl.col("price"))
        .alias("price")
    )
    feat_mutated, excl_mut = build_features_dataset(
        mutated_future_swaps, candidates_df, reserves_df=reserves_df, config=cfg, dataset_mode="LIVE"
    )
    assert excl_mut == excl_pct
    assert feat_orig.equals(feat_mutated)


def test_episode_deduplication_regimes_and_full_pipeline_artifacts(tmp_path: Path) -> None:
    """Test 9b: Episode deduplication collapses repeated ticks; full pipeline emits all artifacts."""
    swaps_df, reserves_df, tokens_df, lifecycle_df, candidates_df, base_t0 = (
        _make_synthetic_research_frames()
    )
    pump_mint = make_pubkey("res-pump-50")

    # Add 2 repeated candidate ticks within episode_gap_s=900s for the same pump
    repeated_cands = pl.concat(
        [
            candidates_df,
            pl.DataFrame(
                [
                    {
                        "mint": pump_mint,
                        "market_regime": MarketType.PUMP_BONDING_CURVE.value,
                        "t0": base_t0 + timedelta(seconds=10),
                    },
                    {
                        "mint": pump_mint,
                        "market_regime": MarketType.PUMP_BONDING_CURVE.value,
                        "t0": base_t0 + timedelta(seconds=20),
                    },
                ]
            ),
        ]
    )

    cfg = ResearchConfig(
        outcome_horizons_min=(1,),
        execution_delay_seconds=3.0,
        bootstrap_iterations=50,
    )
    labels = label_outcomes(
        swaps_df, repeated_cands, config=cfg, reserves_df=reserves_df, lifecycle_df=lifecycle_df
    )
    deduped = deduplicate_episodes(labels, episode_gap_s=900.0)
    pump_eps = deduped.filter(pl.col("mint") == pump_mint)
    assert pump_eps.height == 1
    assert pump_eps.to_dicts()[0]["t0_s"] == pytest.approx(base_t0.timestamp(), rel=1e-9)

    cohorts = assign_cohorts(labels, reserves_df=reserves_df, tokens_df=tokens_df, lifecycle_df=lifecycle_df)
    stats = build_cohort_stats(cohorts)
    assert not stats.is_empty()
    assert set(stats.get_column("market_regime").unique().to_list()) == {
        MarketType.PUMP_BONDING_CURVE.value,
        MarketType.PUMPSWAP_AMM.value,
    }

    # Full pipeline execution writes all 6 required artifacts + dashboard_state.json
    out_dir = tmp_path / "research_out"
    artifacts = run_research_pipeline(
        swaps_df=swaps_df,
        candidates_df=repeated_cands,
        reserves_df=reserves_df,
        tokens_df=tokens_df,
        lifecycle_df=lifecycle_df,
        config=cfg,
        dataset_mode="LIVE",
        output_dir=out_dir,
    )
    for path in (
        artifacts.cohort_stats_path,
        artifacts.features_dataset_path,
        artifacts.outcome_labels_path,
        artifacts.pattern_report_path,
        artifacts.coverage_report_path,
        artifacts.research_summary_path,
        out_dir / "dashboard_state.json",
    ):
        assert path.exists(), f"Missing research artifact: {path}"
        assert path.stat().st_size > 0
