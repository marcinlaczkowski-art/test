"""Zero-look-ahead outcome labeling and execution-cost simulation (Section 13.4 & 13.5).

Uses Polars and DuckDB to label candidate timestamps strictly AFTER entry confirmation
(`t_entry = t0 + execution_delay_seconds`) and strictly separates Bonding Curve
(`PUMP_BONDING_CURVE`) and PumpSwap (`PUMPSWAP_AMM`) market regimes.
"""

from __future__ import annotations

import json
import math
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import polars as pl

from config.settings import ResearchConfig
from data.models import DataQualityFlag, IngestMode, MarketState, MarketType

BONDING_CURVE_REGIME = MarketType.PUMP_BONDING_CURVE.value
NON_STANDARD_CURVE_REGIME = MarketType.PUMP_NON_STANDARD_CURVE.value
PUMPSWAP_REGIME = MarketType.PUMPSWAP_AMM.value

INCOMPLETE_FLAGS: frozenset[str] = frozenset(
    {
        DataQualityFlag.LOG_TRUNCATED.value,
        DataQualityFlag.GAP_DETECTED.value,
        DataQualityFlag.GAP_PARTIAL.value,
        DataQualityFlag.INCOMPLETE.value,
        DataQualityFlag.SLOT_REORGED.value,
    }
)


@dataclass(frozen=True, slots=True)
class JupiterImpactModel:
    """Empirical round-trip price impact model calibrated from legacy `quotes.jsonl`."""

    calibrated: bool
    median_buy_impact_pct: float
    median_sell_impact_pct: float
    reference_sol_in: float
    sample_count: int
    source_path: str | None = None

    @classmethod
    def uncalibrated(cls) -> JupiterImpactModel:
        return cls(
            calibrated=False,
            median_buy_impact_pct=0.0,
            median_sell_impact_pct=0.0,
            reference_sol_in=0.10,
            sample_count=0,
            source_path=None,
        )

    @classmethod
    def from_quotes_jsonl(cls, path: Path) -> JupiterImpactModel:
        """Calibrate empirical entry/exit impact from `quotes.jsonl` file(s)."""
        files: list[Path] = []
        if path.is_file():
            files = [path]
        elif path.is_dir():
            files = sorted(path.rglob("quotes.jsonl"))

        buy_impacts: list[float] = []
        sell_impacts: list[float] = []
        sol_ins: list[float] = []

        for fp in files:
            try:
                text = fp.read_text(encoding="utf-8")
            except OSError:
                continue
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                b_imp = row.get("buy_impact")
                s_imp = row.get("sell_impact")
                sol_in_lam = row.get("sol_in")
                if b_imp is not None and s_imp is not None:
                    try:
                        b_val = abs(float(b_imp))
                        s_val = abs(float(s_imp))
                        if b_val > 1.0:
                            b_val /= 100.0
                        if s_val > 1.0:
                            s_val /= 100.0
                        buy_impacts.append(b_val)
                        sell_impacts.append(s_val)
                        if sol_in_lam is not None and float(sol_in_lam) > 0:
                            sol_ins.append(float(sol_in_lam) / 1e9)
                    except (TypeError, ValueError):
                        continue

        if not buy_impacts:
            return cls.uncalibrated()

        return cls(
            calibrated=True,
            median_buy_impact_pct=float(np.median(buy_impacts)),
            median_sell_impact_pct=float(np.median(sell_impacts)),
            reference_sol_in=float(np.median(sol_ins)) if sol_ins else 0.10,
            sample_count=len(buy_impacts),
            source_path=str(path),
        )

    def estimate_impacts(self, trade_size_sol: float) -> tuple[float, float]:
        """Scale empirical buy and sell price impact fractions to `trade_size_sol`."""
        if not self.calibrated or self.reference_sol_in <= 0:
            return 0.0, 0.0
        scale = max(0.1, min(10.0, trade_size_sol / self.reference_sol_in))
        buy_imp = min(0.95, max(0.0, self.median_buy_impact_pct * scale))
        sell_imp = min(0.95, max(0.0, self.median_sell_impact_pct * scale))
        return buy_imp, sell_imp


def to_epoch_seconds(value: Any) -> float | None:
    """Convert UTC datetime or numeric timestamp into UTC epoch seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if math.isnan(fval) or math.isinf(fval):
            return None
        if fval > 1e12:
            return fval / 1000.0
        return fval
    if isinstance(value, datetime):
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError(f"Naive datetime forbidden by TIMESTAMP_POLICY: {value!r}")
        return value.astimezone(UTC).timestamp()
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError(f"Naive datetime string forbidden: {value!r}")
        return parsed.astimezone(UTC).timestamp()
    raise TypeError(f"Unsupported timestamp type: {type(value).__name__}")


def _expr_epoch_seconds(col_name: str) -> pl.Expr:
    """Polars expression converting Datetime or numeric column into float epoch seconds."""
    return (
        pl.when(pl.col(col_name).is_null())
        .then(None)
        .otherwise(pl.col(col_name).cast(pl.Datetime("us", "UTC")).dt.epoch("us").cast(pl.Float64) / 1e6)
    )


def resolve_causal_timestamps(
    df: pl.DataFrame,
    dataset_mode: str | None = None,
) -> tuple[pl.DataFrame, str, str | None]:
    """Attach canonical `causal_ts` & `causal_ts_s` respecting LIVE vs BACKFILL policy.

    - LIVE: strictly uses `availability_ts` (never substitutes `ts_recv` or `ts_chain`).
    - BACKFILL: strictly uses `ts_chain` and returns explicit `BACKFILL_CHAIN_TS_ONLY` warning.
    - MOCK: uses `availability_ts` when present, otherwise `ts_chain`.
    """
    if df.is_empty():
        out = df.with_columns(
            pl.lit(None, dtype=pl.Datetime("us", "UTC")).alias("causal_ts"),
            pl.lit(None, dtype=pl.Float64).alias("causal_ts_s"),
        )
        mode = dataset_mode or "EMPTY"
        return out, mode, None

    modes_present: set[str] = set()
    if "ingest_mode" in df.columns:
        modes_present = {
            str(v) for v in df.get_column("ingest_mode").drop_nulls().unique().to_list()
        }

    if dataset_mode:
        requested = dataset_mode.upper()
    elif IngestMode.BACKFILL.value in modes_present:
        requested = IngestMode.BACKFILL.value
    elif modes_present == {IngestMode.MOCK.value}:
        requested = IngestMode.MOCK.value
    else:
        requested = IngestMode.LIVE.value

    warning_msg: str | None = None
    if requested.startswith("BACKFILL"):
        effective_mode = "BACKFILL_CHAIN_TS_ONLY"
        warning_msg = (
            "dataset_mode=BACKFILL_CHAIN_TS_ONLY: BACKFILL lacks historical availability_ts; "
            "using ts_chain only. Real-time arrival latency is unmeasured."
        )
        if "ts_chain" not in df.columns:
            raise ValueError("BACKFILL dataset requires `ts_chain` column.")
        out = df.with_columns(
            pl.col("ts_chain").cast(pl.Datetime("us", "UTC")).alias("causal_ts"),
            _expr_epoch_seconds("ts_chain").alias("causal_ts_s"),
        )
    elif requested == IngestMode.MOCK.value:
        effective_mode = "MOCK_SYNTHETIC"
        warning_msg = "dataset_mode=MOCK_SYNTHETIC: synthetic test stream, not real market alpha."
        has_avail = "availability_ts" in df.columns
        has_chain = "ts_chain" in df.columns
        if has_avail and has_chain:
            expr = pl.coalesce(
                [
                    pl.col("availability_ts").cast(pl.Datetime("us", "UTC")),
                    pl.col("ts_chain").cast(pl.Datetime("us", "UTC")),
                ]
            )
        elif has_avail:
            expr = pl.col("availability_ts").cast(pl.Datetime("us", "UTC"))
        elif has_chain:
            expr = pl.col("ts_chain").cast(pl.Datetime("us", "UTC"))
        else:
            raise ValueError("MOCK dataset requires `availability_ts` or `ts_chain`.")
        out = df.with_columns(expr.alias("causal_ts")).with_columns(
            _expr_epoch_seconds("causal_ts").alias("causal_ts_s")
        )
    else:
        effective_mode = "LIVE"
        if "availability_ts" not in df.columns:
            raise ValueError("LIVE dataset requires `availability_ts` column (Section 3.1).")
        out = df.with_columns(
            pl.col("availability_ts").cast(pl.Datetime("us", "UTC")).alias("causal_ts"),
            _expr_epoch_seconds("availability_ts").alias("causal_ts_s"),
        )

    return out, effective_mode, warning_msg


def constant_product_buy_impact(trade_size_sol: float, sol_reserves: float) -> float:
    """Exact x*y=k price impact fraction for buying `trade_size_sol` into `sol_reserves`."""
    if trade_size_sol <= 0 or sol_reserves <= 0:
        return 0.0
    return float(trade_size_sol / (sol_reserves + trade_size_sol))


def constant_product_sell_impact(token_sol_value: float, sol_reserves: float) -> float:
    """Exact x*y=k price impact fraction for selling `token_sol_value` worth into `sol_reserves`."""
    if token_sol_value <= 0 or sol_reserves <= 0:
        return 0.0
    return float(token_sol_value / (sol_reserves + token_sol_value))


def simulate_executable_roundtrip(
    *,
    entry_price: float,
    exit_price: float,
    trade_size_sol: float,
    network_plus_tip_fee_sol: float,
    entry_lp_fee_bps: int | None,
    entry_protocol_fee_bps: int | None,
    exit_lp_fee_bps: int | None,
    exit_protocol_fee_bps: int | None,
    entry_sol_reserves: float | None,
    exit_sol_reserves: float | None,
    jupiter_model: JupiterImpactModel | None = None,
) -> dict[str, Any]:
    """Simulate realistic round-trip execution cost and net SOL return (Section 13.5)."""
    if entry_price <= 0 or exit_price <= 0 or trade_size_sol <= 0:
        return {
            "entry_cost_pct": None,
            "exit_cost_pct": None,
            "price_impact_pct": None,
            "fee_cost_pct": None,
            "fee_status": "UNVERIFIED_ZERO_OR_CONFIG",
            "impact_source": "INVALID_INPUT",
            "executable_net_return": None,
        }

    entry_verified = entry_lp_fee_bps is not None or entry_protocol_fee_bps is not None
    exit_verified = exit_lp_fee_bps is not None or exit_protocol_fee_bps is not None
    if entry_verified and exit_verified:
        entry_fee_bps = float((entry_lp_fee_bps or 0) + (entry_protocol_fee_bps or 0))
        exit_fee_bps = float((exit_lp_fee_bps or 0) + (exit_protocol_fee_bps or 0))
        fee_status = "VERIFIED_EVENT_FEE"
    elif entry_verified:
        entry_fee_bps = float((entry_lp_fee_bps or 0) + (entry_protocol_fee_bps or 0))
        exit_fee_bps = entry_fee_bps
        fee_status = "VERIFIED_EVENT_FEE"
    else:
        entry_fee_bps = 0.0
        exit_fee_bps = 0.0
        fee_status = "UNVERIFIED_ZERO_OR_CONFIG"

    entry_fee_rate = max(0.0, min(0.5, entry_fee_bps / 10_000.0))
    exit_fee_rate = max(0.0, min(0.5, exit_fee_bps / 10_000.0))

    dx_eff = trade_size_sol * (1.0 - entry_fee_rate)
    mtm_ratio = exit_price / entry_price

    if entry_sol_reserves is not None and entry_sol_reserves > 0:
        entry_impact = constant_product_buy_impact(dx_eff, entry_sol_reserves)
        sol_value_at_exit_spot = dx_eff * (1.0 - entry_impact) * mtm_ratio
        exit_res = exit_sol_reserves if (exit_sol_reserves is not None and exit_sol_reserves > 0) else entry_sol_reserves
        exit_impact = constant_product_sell_impact(sol_value_at_exit_spot, exit_res)
        impact_source = "CONSTANT_PRODUCT_RESERVES"
    elif jupiter_model is not None and jupiter_model.calibrated:
        entry_impact, exit_impact = jupiter_model.estimate_impacts(trade_size_sol)
        impact_source = "EMPIRICAL_JUPITER_QUOTES"
    else:
        entry_impact = 0.0
        exit_impact = 0.0
        impact_source = "UNVERIFIED_ZERO_IMPACT"

    gross_sol_out = dx_eff * (1.0 - entry_impact) * mtm_ratio * (1.0 - exit_impact) * (1.0 - exit_fee_rate)
    total_tx_tip_sol = 2.0 * network_plus_tip_fee_sol
    net_sol_out = gross_sol_out - total_tx_tip_sol
    executable_net_return = (net_sol_out / trade_size_sol) - 1.0

    one_leg_tip_pct = network_plus_tip_fee_sol / trade_size_sol
    entry_cost_pct = entry_fee_rate + entry_impact + one_leg_tip_pct
    exit_cost_pct = exit_fee_rate + exit_impact + one_leg_tip_pct
    price_impact_pct = entry_impact + exit_impact
    fee_cost_pct = entry_fee_rate + exit_fee_rate + (2.0 * one_leg_tip_pct)

    return {
        "entry_cost_pct": float(entry_cost_pct),
        "exit_cost_pct": float(exit_cost_pct),
        "price_impact_pct": float(price_impact_pct),
        "fee_cost_pct": float(fee_cost_pct),
        "fee_status": fee_status,
        "impact_source": impact_source,
        "executable_net_return": float(executable_net_return),
    }


def _normalize_swaps_frame(swaps_df: pl.DataFrame, dataset_mode: str | None) -> tuple[pl.DataFrame, str, str | None]:
    """Normalize swap DataFrame schema and resolve causal timestamps."""
    df = swaps_df.clone()
    if "market_regime" not in df.columns:
        if "market_type" in df.columns:
            df = df.with_columns(pl.col("market_type").cast(pl.Utf8).alias("market_regime"))
        else:
            raise ValueError("swaps_df must contain `market_type` or `market_regime`.")

    if "price_in_sol" in df.columns and "price" not in df.columns:
        df = df.with_columns(pl.col("price_in_sol").cast(pl.Float64).alias("price"))
    elif "price" in df.columns:
        df = df.with_columns(pl.col("price").cast(pl.Float64).alias("price"))
    else:
        raise ValueError("swaps_df must contain `price` or `price_in_sol`.")

    if "market_id" not in df.columns:
        df = df.with_columns(
            (pl.col("mint").cast(pl.Utf8) + pl.lit(":") + pl.col("market_regime").cast(pl.Utf8)).alias("market_id")
        )
    if "data_quality" not in df.columns:
        df = df.with_columns(pl.lit(DataQualityFlag.CLEAN.value).alias("data_quality"))
    if "lp_fee_bps" not in df.columns:
        df = df.with_columns(pl.lit(None, dtype=pl.Int64).alias("lp_fee_bps"))
    if "protocol_fee_bps" not in df.columns:
        df = df.with_columns(pl.lit(None, dtype=pl.Int64).alias("protocol_fee_bps"))

    df, effective_mode, warning = resolve_causal_timestamps(df, dataset_mode=dataset_mode)
    df = df.filter(pl.col("causal_ts_s").is_not_null() & (pl.col("price") > 0))
    df = df.sort(["mint", "market_regime", "causal_ts_s"])
    return df, effective_mode, warning


def _normalize_reserves_frame(
    reserves_df: pl.DataFrame | None,
    dataset_mode: str,
) -> pl.DataFrame | None:
    """Normalize reserve snapshots and derive effective SOL reserves column."""
    if reserves_df is None or reserves_df.is_empty():
        return None
    df = reserves_df.clone()
    if "market_regime" not in df.columns and "market_type" in df.columns:
        df = df.with_columns(pl.col("market_type").cast(pl.Utf8).alias("market_regime"))

    ts_col = "ts_chain" if dataset_mode.startswith("BACKFILL") else (
        "ts_recv" if "ts_recv" in df.columns else "ts_chain"
    )
    if "availability_ts" in df.columns and dataset_mode == "LIVE":
        ts_col = "availability_ts"

    df = df.with_columns(_expr_epoch_seconds(ts_col).alias("res_ts_s"))

    sol_exprs: list[pl.Expr] = []
    if "virtual_sol_reserves" in df.columns:
        sol_exprs.append(pl.col("virtual_sol_reserves").cast(pl.Float64) / 1e9)
    if "real_sol_reserves" in df.columns:
        sol_exprs.append(pl.col("real_sol_reserves").cast(pl.Float64) / 1e9)
    if "sol_reserves_ui" in df.columns:
        sol_exprs.append(pl.col("sol_reserves_ui").cast(pl.Float64))
    if not sol_exprs:
        return None

    df = df.with_columns(pl.coalesce(sol_exprs).alias("effective_sol_reserves"))
    df = df.filter(pl.col("res_ts_s").is_not_null() & (pl.col("effective_sol_reserves") > 0))
    return df.sort(["mint", "market_regime", "res_ts_s"])


def _normalize_lifecycle_frame(
    lifecycle_df: pl.DataFrame | None,
    dataset_mode: str,
) -> dict[str, list[float]]:
    """Build per-mint sorted graduation timestamps (epoch seconds)."""
    grad_times: dict[str, list[float]] = {}
    if lifecycle_df is None or lifecycle_df.is_empty():
        return grad_times

    ts_col = "ts_chain" if dataset_mode.startswith("BACKFILL") else (
        "ts_recv" if "ts_recv" in lifecycle_df.columns else "ts_chain"
    )
    df = lifecycle_df.with_columns(_expr_epoch_seconds(ts_col).alias("lc_ts_s")).filter(
        (pl.col("new_state").cast(pl.Utf8) == MarketState.GRADUATED.value)
        & pl.col("lc_ts_s").is_not_null()
    )
    for row in df.select(["mint", "lc_ts_s"]).iter_rows(named=True):
        grad_times.setdefault(str(row["mint"]), []).append(float(row["lc_ts_s"]))
    for mint_key in grad_times:
        grad_times[mint_key].sort()
    return grad_times


def label_outcomes(
    swaps_df: pl.DataFrame,
    candidates_df: pl.DataFrame,
    *,
    config: ResearchConfig | None = None,
    reserves_df: pl.DataFrame | None = None,
    lifecycle_df: pl.DataFrame | None = None,
    jupiter_model: JupiterImpactModel | None = None,
    dataset_mode: str | None = None,
) -> pl.DataFrame:
    """Compute zero-look-ahead outcome labels across all 5 horizons and 8 events.

    Strictly guarantees:
    1. Outcomes NEVER read any observation prior to `t_entry = t0 + execution_delay_seconds`.
    2. Bonding Curve and PumpSwap series are NEVER merged across `market_regime`.
    3. Both Mark-to-Market (13.4) and Executable (13.5) return sets are emitted.
    """
    cfg = config or ResearchConfig()
    norm_swaps, effective_mode, dataset_warning = _normalize_swaps_frame(swaps_df, dataset_mode)
    norm_reserves = _normalize_reserves_frame(reserves_df, effective_mode)
    grad_map = _normalize_lifecycle_frame(lifecycle_df, effective_mode)

    if candidates_df.is_empty() or norm_swaps.is_empty():
        return pl.DataFrame()

    cand = candidates_df.clone()
    if "market_regime" not in cand.columns and "market_type" in cand.columns:
        cand = cand.with_columns(pl.col("market_type").cast(pl.Utf8).alias("market_regime"))
    if "t0_s" not in cand.columns:
        cand = cand.with_columns(_expr_epoch_seconds("t0").alias("t0_s"))

    # Group swaps by (mint, market_regime) into numpy arrays for fast exact zero-look-ahead slicing
    grouped_swaps: dict[tuple[str, str], dict[str, Any]] = {}
    for (mint_val, regime_val), sub in norm_swaps.partition_by(
        ["mint", "market_regime"], as_dict=True, maintain_order=True
    ).items():
        grouped_swaps[(str(mint_val), str(regime_val))] = {
            "ts": sub.get_column("causal_ts_s").to_numpy(),
            "price": sub.get_column("price").to_numpy(),
            "lp_fee": sub.get_column("lp_fee_bps").to_list(),
            "proto_fee": sub.get_column("protocol_fee_bps").to_list(),
            "dq": sub.get_column("data_quality").to_list(),
        }

    # Also record PumpSwap appearance timestamps per mint to detect migration even if lifecycle_df absent
    pumpswap_first_ts: dict[str, float] = {}
    for (mint_val, regime_val), data_dict in grouped_swaps.items():
        if regime_val == PUMPSWAP_REGIME and len(data_dict["ts"]) > 0:
            pumpswap_first_ts[mint_val] = float(data_dict["ts"][0])

    grouped_reserves: dict[tuple[str, str], dict[str, Any]] = {}
    if norm_reserves is not None:
        for (mint_val, regime_val), sub in norm_reserves.partition_by(
            ["mint", "market_regime"], as_dict=True, maintain_order=True
        ).items():
            grouped_reserves[(str(mint_val), str(regime_val))] = {
                "ts": sub.get_column("res_ts_s").to_numpy(),
                "sol": sub.get_column("effective_sol_reserves").to_numpy(),
            }

    delay_s = float(cfg.execution_delay_seconds)
    trade_size_sol = float(cfg.sim_trade_size_sol)
    tx_tip_sol = float(cfg.network_plus_tip_fee_sol)

    rows: list[dict[str, Any]] = []
    for c_row in cand.iter_rows(named=True):
        mint = str(c_row["mint"])
        regime = str(c_row["market_regime"])
        t0_s = float(c_row["t0_s"])
        t_entry_s = t0_s + delay_s
        market_id = str(c_row.get("market_id") or f"{mint}:{regime}")

        series = grouped_swaps.get((mint, regime))
        res_series = grouped_reserves.get((mint, regime))

        for horizon_min in cfg.outcome_horizons_min:
            horizon_s = float(horizon_min) * 60.0
            t_end_s = t_entry_s + horizon_s

            base_row: dict[str, Any] = {
                "mint": mint,
                "market_id": market_id,
                "market_regime": regime,
                "t0_s": t0_s,
                "t0": datetime.fromtimestamp(t0_s, tz=UTC),
                "t_entry_s": t_entry_s,
                "t_entry": datetime.fromtimestamp(t_entry_s, tz=UTC),
                "execution_delay_seconds": delay_s,
                "horizon_min": int(horizon_min),
                "dataset_mode": effective_mode,
                "dataset_warning": dataset_warning,
            }

            if series is None or len(series["ts"]) == 0:
                rows.append(_empty_outcome_row(base_row, status="NO_REGIME_DATA"))
                continue

            ts_arr: np.ndarray = series["ts"]
            px_arr: np.ndarray = series["price"]

            # STRICT ZERO-LOOK-AHEAD BOUND: first index >= t_entry_s (NEVER < t_entry_s!)
            idx_start = int(np.searchsorted(ts_arr, t_entry_s, side="left"))
            idx_end = int(np.searchsorted(ts_arr, t_end_s, side="right"))

            if idx_start >= idx_end:
                rows.append(_empty_outcome_row(base_row, status="NO_POST_ENTRY_DATA"))
                continue

            slice_ts = ts_arr[idx_start:idx_end]
            slice_px = px_arr[idx_start:idx_end]
            slice_dq = series["dq"][idx_start:idx_end]

            # Fail-closed check: flag if post-entry horizon contains truncated/gapped events
            has_incomplete = any(str(flag) in INCOMPLETE_FLAGS for flag in slice_dq)

            entry_obs_ts_s = float(slice_ts[0])
            entry_price = float(slice_px[0])
            exit_price = float(slice_px[-1])

            if entry_price <= 0:
                rows.append(_empty_outcome_row(base_row, status="INVALID_ENTRY_PRICE"))
                continue

            rel_rets = (slice_px / entry_price) - 1.0
            ret_end = float(rel_rets[-1])
            mfe_idx = int(np.argmax(rel_rets))
            mfe = float(rel_rets[mfe_idx])
            mae = float(np.min(rel_rets))

            running_peak = np.maximum.accumulate(slice_px)
            drawdowns = (slice_px / running_peak) - 1.0
            max_drawdown = float(np.min(drawdowns))

            move_duration_s = float(slice_ts[mfe_idx] - entry_obs_ts_s)
            giveback_ratio = float(max(0.0, (mfe - ret_end) / mfe)) if mfe > 1e-9 else None

            target_hits = np.where(rel_rets >= cfg.pump_50_pct)[0]
            time_to_target_s = (
                float(slice_ts[int(target_hits[0])] - entry_obs_ts_s) if len(target_hits) > 0 else None
            )

            invalid_hits = np.where(rel_rets <= cfg.dump_pct)[0]
            time_to_invalidation_s = (
                float(slice_ts[int(invalid_hits[0])] - entry_obs_ts_s) if len(invalid_hits) > 0 else None
            )

            # 8 Outcome Events
            pump_50 = bool(mfe >= cfg.pump_50_pct)
            pump_100 = bool(mfe >= cfg.pump_100_pct)
            pump_300 = bool(mfe >= cfg.pump_300_pct)
            dump = bool(mae <= cfg.dump_pct)
            stagnation = bool(
                abs(ret_end) <= cfg.stagnation_band_pct
                and mfe <= cfg.stagnation_band_pct
                and mae >= -cfg.stagnation_band_pct
            )
            failed_breakout = bool(
                mfe >= cfg.failed_breakout_min_mfe_pct and ret_end <= cfg.failed_breakout_end_max_pct
            )

            migrated_lc = any(t0_s < g_ts <= t_end_s for g_ts in grad_map.get(mint, []))
            ps_ts = pumpswap_first_ts.get(mint)
            migrated_ps = ps_ts is not None and t0_s < ps_ts <= t_end_s
            migration = bool(migrated_lc or migrated_ps)

            # Reserves for executable simulation & liquidity_loss (strictly >= t_entry_s)
            entry_sol_res: float | None = None
            exit_sol_res: float | None = None
            liquidity_loss = False
            if res_series is not None and len(res_series["ts"]) > 0:
                rts = res_series["ts"]
                rsol = res_series["sol"]
                r_start = int(np.searchsorted(rts, t_entry_s, side="left"))
                r_end = int(np.searchsorted(rts, t_end_s, side="right"))
                if r_start < r_end:
                    r_slice = rsol[r_start:r_end]
                    entry_sol_res = float(r_slice[0])
                    exit_sol_res = float(r_slice[-1])
                    min_sol_res = float(np.min(r_slice))
                    if entry_sol_res > 0 and (min_sol_res / entry_sol_res - 1.0) <= cfg.liquidity_loss_pct:
                        liquidity_loss = True

            exec_sim = simulate_executable_roundtrip(
                entry_price=entry_price,
                exit_price=exit_price,
                trade_size_sol=trade_size_sol,
                network_plus_tip_fee_sol=tx_tip_sol,
                entry_lp_fee_bps=series["lp_fee"][idx_start],
                entry_protocol_fee_bps=series["proto_fee"][idx_start],
                exit_lp_fee_bps=series["lp_fee"][idx_end - 1],
                exit_protocol_fee_bps=series["proto_fee"][idx_end - 1],
                entry_sol_reserves=entry_sol_res,
                exit_sol_reserves=exit_sol_res,
                jupiter_model=jupiter_model,
            )

            rows.append(
                {
                    **base_row,
                    "label_status": "INCOMPLETE_HORIZON" if has_incomplete else "VALID",
                    "has_incomplete_data": has_incomplete,
                    "entry_obs_ts_s": entry_obs_ts_s,
                    "entry_price": entry_price,
                    "exit_price": exit_price,
                    "n_post_entry_obs": int(len(slice_ts)),
                    "ret_end": ret_end,
                    "mfe": mfe,
                    "mae": mae,
                    "time_to_target_s": time_to_target_s,
                    "time_to_invalidation_s": time_to_invalidation_s,
                    "max_drawdown": max_drawdown,
                    "move_duration_s": move_duration_s,
                    "giveback_ratio": giveback_ratio,
                    "pump_50": pump_50,
                    "pump_100": pump_100,
                    "pump_300": pump_300,
                    "dump": dump,
                    "stagnation": stagnation,
                    "failed_breakout": failed_breakout,
                    "migration": migration,
                    "liquidity_loss": liquidity_loss,
                    **exec_sim,
                }
            )

    out_df = pl.DataFrame(rows, infer_schema_length=None)
    # Verify zero-look-ahead invariant via DuckDB SQL over Parquet (no pyarrow required)
    if not out_df.is_empty():
        bad_rows = duckdb_fetch_one(
            {"labels_tbl": out_df},
            """
            SELECT COUNT(*) FROM labels_tbl
            WHERE entry_obs_ts_s IS NOT NULL AND entry_obs_ts_s < t_entry_s
            """,
        )
        if bad_rows and int(bad_rows[0]) > 0:
            raise AssertionError(
                f"ZERO_LOOKAHEAD_VIOLATION: {bad_rows[0]} labels used entry_obs_ts_s < t_entry_s"
            )
    return out_df


def duckdb_query_polars(tables: dict[str, pl.DataFrame], sql: str) -> pl.DataFrame:
    """Execute DuckDB SQL over Polars DataFrames via native Parquet IPC (no pyarrow/pytz required)."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        con = duckdb.connect()
        try:
            for name, frame in tables.items():
                pq_path = tmp_path / f"{name}.parquet"
                frame.write_parquet(pq_path)
                escaped = str(pq_path).replace("'", "''")
                con.execute(f"CREATE TEMP VIEW {name} AS SELECT * FROM read_parquet('{escaped}')")
            out_pq = tmp_path / "_duckdb_result.parquet"
            out_escaped = str(out_pq).replace("'", "''")
            clean_sql = sql.strip().rstrip(";")
            con.execute(f"COPY ({clean_sql}) TO '{out_escaped}' (FORMAT PARQUET)")
            return pl.read_parquet(out_pq)
        finally:
            con.close()


def duckdb_fetch_one(tables: dict[str, pl.DataFrame], sql: str) -> tuple[Any, ...] | None:
    """Execute DuckDB SQL returning a single row over Polars DataFrames without pyarrow."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        con = duckdb.connect()
        try:
            for name, frame in tables.items():
                pq_path = tmp_path / f"{name}.parquet"
                frame.write_parquet(pq_path)
                escaped = str(pq_path).replace("'", "''")
                con.execute(f"CREATE TEMP VIEW {name} AS SELECT * FROM read_parquet('{escaped}')")
            return con.execute(sql).fetchone()
        finally:
            con.close()


def _empty_outcome_row(base_row: dict[str, Any], *, status: str) -> dict[str, Any]:
    return {
        **base_row,
        "label_status": status,
        "has_incomplete_data": True,
        "entry_obs_ts_s": None,
        "entry_price": None,
        "exit_price": None,
        "n_post_entry_obs": 0,
        "ret_end": None,
        "mfe": None,
        "mae": None,
        "time_to_target_s": None,
        "time_to_invalidation_s": None,
        "max_drawdown": None,
        "move_duration_s": None,
        "giveback_ratio": None,
        "pump_50": False,
        "pump_100": False,
        "pump_300": False,
        "dump": False,
        "stagnation": False,
        "failed_breakout": False,
        "migration": False,
        "liquidity_loss": False,
        "entry_cost_pct": None,
        "exit_cost_pct": None,
        "price_impact_pct": None,
        "fee_cost_pct": None,
        "fee_status": "UNVERIFIED_ZERO_OR_CONFIG",
        "impact_source": "NO_DATA",
        "executable_net_return": None,
    }


def summarize_outcomes_by_regime_duckdb(labels_df: pl.DataFrame) -> pl.DataFrame:
    """Use DuckDB SQL to summarize outcomes strictly separated by `market_regime` and `horizon_min`."""
    if labels_df.is_empty():
        return pl.DataFrame()
    return duckdb_query_polars(
        {"labels_tbl": labels_df},
        """
        SELECT
            market_regime,
            horizon_min,
            COUNT(*) AS total_rows,
            COUNT(*) FILTER (WHERE label_status = 'VALID') AS valid_rows,
            COUNT(DISTINCT mint) FILTER (WHERE label_status = 'VALID') AS distinct_mints,
            AVG(ret_end) FILTER (WHERE label_status = 'VALID') AS mean_mtm_ret,
            MEDIAN(ret_end) FILTER (WHERE label_status = 'VALID') AS median_mtm_ret,
            AVG(executable_net_return) FILTER (WHERE label_status = 'VALID') AS mean_exec_net_ret,
            MEDIAN(executable_net_return) FILTER (WHERE label_status = 'VALID') AS median_exec_net_ret,
            AVG(CASE WHEN pump_50 THEN 1.0 ELSE 0.0 END) FILTER (WHERE label_status = 'VALID') AS pump_50_rate,
            AVG(CASE WHEN pump_100 THEN 1.0 ELSE 0.0 END) FILTER (WHERE label_status = 'VALID') AS pump_100_rate,
            AVG(CASE WHEN failed_breakout THEN 1.0 ELSE 0.0 END) FILTER (WHERE label_status = 'VALID') AS failed_breakout_rate,
            AVG(CASE WHEN dump THEN 1.0 ELSE 0.0 END) FILTER (WHERE label_status = 'VALID') AS dump_rate
        FROM labels_tbl
        GROUP BY market_regime, horizon_min
        ORDER BY market_regime, horizon_min
        """,
    )
