"""Zero-look-ahead feature engineering, hypothesis validation, and research reporting (Section 13).

Implements:
- Pre-event windows (30m, 15m, 10m, 5m, 1m) and multi-interval OHLCV bars (15s, 1m, 5m)
  strictly using events with `causal_ts <= t0`.
- Explicit `empty_bar_ratio` reporting for 15s, 1m, and 5m bars.
- The 7 Section 13.1 hypothesis features (buyer_acceleration, net_sol_inflow,
  higher_lows_score via zigzag, volatility_compression, unique_traders_growth,
  amm_reserve_absorption, trend_consistency).
- Fail-closed exclusion of truncated/gapped windows with exact `excluded_incomplete_pct`.
- Non-ML statistical validation: token-disjoint split, chronological split,
  multi-fold walk-forward split, token-level bootstrap 95% CI, and matched
  random-entry baseline comparison.
- Outputs the 6 required research artifacts into `output_dir`.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from config.settings import LifecycleConfig, ResearchConfig
from data.models import SwapSide
from research.cohort_builder import assign_cohorts, build_cohort_stats
from research.market_coverage_report import ReferenceCoverageCounts, build_coverage_report
from research.outcome_labels import (
    INCOMPLETE_FLAGS,
    JupiterImpactModel,
    duckdb_query_polars,
    label_outcomes,
    resolve_causal_timestamps,
)

Bar = tuple[float, float, float, float, float]


@dataclass(frozen=True, slots=True)
class ResearchArtifacts:
    """Paths and summary metrics returned by `run_research_pipeline`."""

    output_dir: Path
    cohort_stats_path: Path
    features_dataset_path: Path
    outcome_labels_path: Path
    pattern_report_path: Path
    coverage_report_path: Path
    research_summary_path: Path
    dataset_mode: str
    dataset_warning: str | None
    excluded_incomplete_pct: float
    total_candidates: int
    valid_episodes: int


def build_causal_bars(
    ts_arr: np.ndarray,
    px_arr: np.ndarray,
    sol_arr: np.ndarray,
    *,
    t0_s: float,
    window_min: int,
    interval_sec: int,
) -> tuple[list[Bar], float]:
    """Build forward-filled causal OHLCV bars in `[t0_s - window_min*60, t0_s]` and empty bar ratio."""
    total_slots = max(1, int((window_min * 60) // interval_sec))
    start_s = t0_s - float(total_slots * interval_sec)

    # Filter strictly causal events <= t0_s
    end_idx = int(np.searchsorted(ts_arr, t0_s, side="right"))
    if end_idx == 0:
        return [], 1.0

    hist_ts = ts_arr[:end_idx]
    hist_px = px_arr[:end_idx]
    hist_sol = sol_arr[:end_idx]

    start_idx = int(np.searchsorted(hist_ts, start_s, side="left"))
    win_ts = hist_ts[start_idx:]
    win_px = hist_px[start_idx:]
    win_sol = hist_sol[start_idx:]

    if len(win_ts) == 0:
        return [], 1.0

    # Anchor initial close from latest observation before window start if available
    last_close = float(hist_px[start_idx - 1]) if start_idx > 0 else float(win_px[0])

    buckets: dict[int, list[tuple[float, float]]] = {}
    for ts_v, px_v, sol_v in zip(win_ts, win_px, win_sol, strict=True):
        slot_idx = int((float(ts_v) - start_s) // interval_sec)
        slot_idx = max(0, min(total_slots - 1, slot_idx))
        buckets.setdefault(slot_idx, []).append((float(px_v), float(sol_v)))

    bars: list[Bar] = []
    empty_count = 0
    for idx in range(total_slots):
        items = buckets.get(idx)
        if not items:
            empty_count += 1
            bars.append((last_close, last_close, last_close, last_close, 0.0))
        else:
            o = items[0][0]
            h = max(p for p, _ in items)
            lo = min(p for p, _ in items)
            c = items[-1][0]
            vol = sum(v for _, v in items)
            bars.append((o, h, lo, c, vol))
            last_close = c

    empty_ratio = float(empty_count / total_slots)
    return bars, empty_ratio


def zigzag_pivots(bars: list[Bar], threshold: float = 0.05) -> list[tuple[str, float, int]]:
    """Causal zigzag pivot confirmation adapted from `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/swing.py`.

    A high pivot is only appended once price drops >= `threshold` from it (and vice-versa for low),
    guaranteeing every returned pivot is confirmed strictly within the supplied causal `bars`.
    """
    pivots: list[tuple[str, float, int]] = []
    if not bars:
        return pivots
    direction = 0
    hi, hi_i = bars[0][1], 0
    lo, lo_i = bars[0][2], 0
    for k, bar in enumerate(bars):
        h, low = bar[1], bar[2]
        if direction == 0:
            if h >= hi:
                hi, hi_i = h, k
            if low <= lo:
                lo, lo_i = low, k
            if lo > 0 and h >= lo * (1.0 + threshold) and lo_i <= hi_i:
                pivots.append(("L", lo, lo_i))
                direction, hi, hi_i = 1, h, k
            elif hi > 0 and low <= hi * (1.0 - threshold) and hi_i <= lo_i:
                pivots.append(("H", hi, hi_i))
                direction, lo, lo_i = -1, low, k
        elif direction == 1:
            if h >= hi:
                hi, hi_i = h, k
            if hi > 0 and low <= hi * (1.0 - threshold):
                pivots.append(("H", hi, hi_i))
                direction, lo, lo_i = -1, low, k
        else:
            if low <= lo:
                lo, lo_i = low, k
            if lo > 0 and h >= lo * (1.0 + threshold):
                pivots.append(("L", lo, lo_i))
                direction, hi, hi_i = 1, h, k
    return pivots


def compute_higher_lows_score(bars: list[Bar], threshold: float = 0.05) -> tuple[float | None, int]:
    """Compute higher-lows consistency score in [0, 1] from confirmed zigzag lows."""
    pivots = zigzag_pivots(bars, threshold=threshold)
    lows = [p[1] for p in pivots if p[0] == "L"]
    if len(lows) < 2:
        return None, len(lows)
    rising_pairs = sum(1 for a, b in zip(lows, lows[1:], strict=False) if b > a)
    return float(rising_pairs / (len(lows) - 1)), len(lows)


def _ema(xs: list[float], n: int) -> float:
    alpha = 2.0 / (n + 1)
    val = xs[0]
    for x in xs[1:]:
        val = alpha * x + (1.0 - alpha) * val
    return val


def _log_slope(xs: list[float]) -> float:
    ys = [math.log(max(x, 1e-18)) for x in xs]
    n = len(ys)
    if n < 2:
        return 0.0
    mx = (n - 1) / 2.0
    my = sum(ys) / n
    den = sum((i - mx) ** 2 for i in range(n))
    return sum((i - mx) * (y - my) for i, y in enumerate(ys)) / den if den > 0 else 0.0


def compute_trend_consistency(bars_1m: list[Bar]) -> tuple[float | None, float | None]:
    """Causal trend score & log-price slope adapted from `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/trend.py`."""
    if len(bars_1m) < 13:
        return None, None
    closes = [b[3] for b in bars_1m]
    if min(closes[-13:]) <= 0:
        return None, None
    c = closes[-1]
    e4 = _ema(closes[-24:], 4)
    e12 = _ema(closes[-36:], 12)
    ch_s = c / closes[-5] - 1.0
    ch_l = c / closes[-13] - 1.0
    low_now = min(b[2] for b in bars_1m[-4:])
    low_prev = min(b[2] for b in bars_1m[-8:-4])
    sl = _log_slope(closes[-8:])
    checks = (
        e4 > e12,
        c > e12,
        ch_s > 0.0,
        ch_l > 0.0,
        low_now > low_prev,
        sl > 0.0,
    )
    score = sum(1 for ok in checks if ok)
    return float(score / 6.0), float(sl)


def _normalize_feature_inputs(
    swaps_df: pl.DataFrame,
    dataset_mode: str | None,
) -> tuple[pl.DataFrame, str, str | None]:
    df = swaps_df.clone()
    if "market_regime" not in df.columns:
        if "market_type" in df.columns:
            df = df.with_columns(pl.col("market_type").cast(pl.Utf8).alias("market_regime"))
        else:
            raise ValueError("swaps_df must contain `market_type` or `market_regime`.")

    if "price_in_sol" in df.columns and "price" not in df.columns:
        df = df.with_columns(pl.col("price_in_sol").cast(pl.Float64).alias("price"))
    else:
        df = df.with_columns(pl.col("price").cast(pl.Float64).alias("price"))

    if "sol_equivalent_ui" in df.columns:
        df = df.with_columns(
            pl.coalesce(
                [
                    pl.col("sol_equivalent_ui").cast(pl.Float64),
                    pl.col("quote_amount_ui").cast(pl.Float64)
                    if "quote_amount_ui" in df.columns
                    else pl.lit(0.0),
                ]
            ).alias("sol_ui")
        )
    elif "quote_amount_ui" in df.columns:
        df = df.with_columns(pl.col("quote_amount_ui").cast(pl.Float64).alias("sol_ui"))
    elif "sol_amount" in df.columns:
        df = df.with_columns(pl.col("sol_amount").cast(pl.Float64).alias("sol_ui"))
    else:
        df = df.with_columns(pl.lit(0.0).alias("sol_ui"))

    if "side" not in df.columns:
        df = df.with_columns(pl.lit(SwapSide.BUY.value).alias("side"))
    if "trader" not in df.columns:
        df = df.with_columns(pl.lit(None, dtype=pl.Utf8).alias("trader"))
    if "trader_api" not in df.columns:
        df = df.with_columns(pl.lit(None, dtype=pl.Utf8).alias("trader_api"))
    if "data_quality" not in df.columns:
        df = df.with_columns(pl.lit("CLEAN").alias("data_quality"))

    df, effective_mode, warning = resolve_causal_timestamps(df, dataset_mode=dataset_mode)
    df = df.filter(pl.col("causal_ts_s").is_not_null() & (pl.col("price") > 0))
    return df.sort(["mint", "market_regime", "causal_ts_s"]), effective_mode, warning


def build_features_dataset(
    swaps_df: pl.DataFrame,
    candidates_df: pl.DataFrame,
    *,
    reserves_df: pl.DataFrame | None = None,
    config: ResearchConfig | None = None,
    dataset_mode: str | None = None,
) -> tuple[pl.DataFrame, float]:
    """Compute pre-event causal features strictly `<= t0` and apply Fail-Closed completeness checks.

    Returns `(features_df, excluded_incomplete_pct)`.
    """
    cfg = config or ResearchConfig()
    norm_swaps, effective_mode, _ = _normalize_feature_inputs(swaps_df, dataset_mode)
    if candidates_df.is_empty() or norm_swaps.is_empty():
        return pl.DataFrame(), 0.0

    cand = candidates_df.clone()
    if "market_regime" not in cand.columns and "market_type" in cand.columns:
        cand = cand.with_columns(pl.col("market_type").cast(pl.Utf8).alias("market_regime"))
    if "t0_s" not in cand.columns:
        cand = cand.with_columns(
            (pl.col("t0").cast(pl.Datetime("us", "UTC")).dt.epoch("us").cast(pl.Float64) / 1e6).alias("t0_s")
        )

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for (mint_v, reg_v), sub in norm_swaps.partition_by(
        ["mint", "market_regime"], as_dict=True, maintain_order=True
    ).items():
        trader_eff = [
            t if t is not None else ta
            for t, ta in zip(
                sub.get_column("trader").to_list(),
                sub.get_column("trader_api").to_list(),
                strict=True,
            )
        ]
        grouped[(str(mint_v), str(reg_v))] = {
            "ts": sub.get_column("causal_ts_s").to_numpy(),
            "px": sub.get_column("price").to_numpy(),
            "sol": sub.get_column("sol_ui").to_numpy(),
            "is_buy": np.array([str(s).upper() == SwapSide.BUY.value for s in sub.get_column("side").to_list()]),
            "trader": trader_eff,
            "dq": sub.get_column("data_quality").to_list(),
        }

    res_grouped: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]] = {}
    if reserves_df is not None and not reserves_df.is_empty():
        rdf = reserves_df.clone()
        if "market_regime" not in rdf.columns and "market_type" in rdf.columns:
            rdf = rdf.with_columns(pl.col("market_type").cast(pl.Utf8).alias("market_regime"))
        ts_col = "ts_chain" if effective_mode.startswith("BACKFILL") else (
            "availability_ts" if effective_mode == "LIVE" and "availability_ts" in rdf.columns else "ts_recv"
        )
        sol_col = (
            "virtual_sol_reserves"
            if "virtual_sol_reserves" in rdf.columns
            else ("real_sol_reserves" if "real_sol_reserves" in rdf.columns else None)
        )
        if sol_col is not None and ts_col in rdf.columns:
            rdf = (
                rdf.with_columns(
                    (
                        pl.col(ts_col).cast(pl.Datetime("us", "UTC")).dt.epoch("us").cast(pl.Float64) / 1e6
                    ).alias("_ts_s"),
                    (pl.col(sol_col).cast(pl.Float64) / 1e9).alias("_sol_res"),
                )
                .filter(pl.col("_ts_s").is_not_null() & (pl.col("_sol_res") > 0))
                .sort(["mint", "market_regime", "_ts_s"])
            )
            for (mint_v, reg_v), sub in rdf.partition_by(
                ["mint", "market_regime"], as_dict=True, maintain_order=True
            ).items():
                res_grouped[(str(mint_v), str(reg_v))] = (
                    sub.get_column("_ts_s").to_numpy(),
                    sub.get_column("_sol_res").to_numpy(),
                )

    max_win_min = max(cfg.pre_event_windows_min)
    max_win_s = float(max_win_min) * 60.0
    total_cand = int(cand.height)
    excluded_incomplete = 0
    feature_rows: list[dict[str, Any]] = []

    for c_row in cand.iter_rows(named=True):
        mint = str(c_row["mint"])
        regime = str(c_row["market_regime"])
        t0_s = float(c_row["t0_s"])
        series = grouped.get((mint, regime))
        if series is None:
            excluded_incomplete += 1
            continue

        ts_arr: np.ndarray = series["ts"]
        px_arr: np.ndarray = series["px"]
        sol_arr: np.ndarray = series["sol"]
        is_buy_arr: np.ndarray = series["is_buy"]

        # STRICT ZERO-LOOK-AHEAD BOUND: only events <= t0_s
        idx_t0 = int(np.searchsorted(ts_arr, t0_s, side="right"))
        idx_win_start = int(np.searchsorted(ts_arr[:idx_t0], t0_s - max_win_s, side="left"))

        if idx_t0 <= idx_win_start:
            excluded_incomplete += 1
            continue

        # Fail Closed check on pre-event window data quality
        win_dq = series["dq"][idx_win_start:idx_t0]
        if any(str(flag) in INCOMPLETE_FLAGS for flag in win_dq):
            excluded_incomplete += 1
            continue

        # Multi-window stats (30m, 15m, 10m, 5m, 1m) strictly <= t0_s
        win_stats: dict[int, dict[str, Any]] = {}
        for w_min in cfg.pre_event_windows_min:
            w_start = int(np.searchsorted(ts_arr[:idx_t0], t0_s - float(w_min) * 60.0, side="left"))
            sl_buy = is_buy_arr[w_start:idx_t0]
            sl_sol = sol_arr[w_start:idx_t0]
            buys = int(np.sum(sl_buy))
            sells = int(len(sl_buy) - buys)
            buy_sol = float(np.sum(sl_sol[sl_buy])) if buys > 0 else 0.0
            sell_sol = float(np.sum(sl_sol[~sl_buy])) if sells > 0 else 0.0
            traders_slice = [t for t in series["trader"][w_start:idx_t0] if t is not None]
            uniq_traders = len(set(traders_slice)) if traders_slice else None
            win_stats[w_min] = {
                "trades": buys + sells,
                "buys": buys,
                "sells": sells,
                "buy_sol": buy_sol,
                "sell_sol": sell_sol,
                "net_sol": buy_sol - sell_sol,
                "total_sol": buy_sol + sell_sol,
                "uniq_traders": uniq_traders,
            }

        # Multi-interval causal bars (15s, 1m, 5m) over 30m window + explicit empty_bar_ratio
        bars_15s, empty_15s = build_causal_bars(
            ts_arr, px_arr, sol_arr, t0_s=t0_s, window_min=max_win_min, interval_sec=15
        )
        bars_1m, empty_1m = build_causal_bars(
            ts_arr, px_arr, sol_arr, t0_s=t0_s, window_min=max_win_min, interval_sec=60
        )
        _, empty_5m = build_causal_bars(
            ts_arr, px_arr, sol_arr, t0_s=t0_s, window_min=max_win_min, interval_sec=300
        )

        # 1. buyer_acceleration (recent 1m vs prior 4m inside 5m)
        buys_1m = win_stats[1]["buys"]
        buys_5m = win_stats[5]["buys"]
        prior_4m_rate = max(0.0, float(buys_5m - buys_1m) / 4.0)
        buyer_acceleration = float((buys_1m - prior_4m_rate) / (prior_4m_rate + 1.0))

        # 2. net_sol_inflow
        net_sol_inflow_5m = float(win_stats[5]["net_sol"])

        # 3. higher_lows_score (causal zigzag on 15s bars <= t0)
        hl_score, hl_pivot_count = compute_higher_lows_score(bars_15s, threshold=0.05)

        # 4. volatility_compression (1m std vs 15m std on 15s closes <= t0)
        if len(bars_15s) >= 60:
            c_15m = np.array([b[3] for b in bars_15s[-60:]], dtype=float)
            c_1m = np.array([b[3] for b in bars_15s[-4:]], dtype=float)
            rets_15m = np.diff(np.log(np.maximum(c_15m, 1e-18)))
            rets_1m = np.diff(np.log(np.maximum(c_1m, 1e-18)))
            std_15m = float(np.std(rets_15m))
            std_1m = float(np.std(rets_1m))
            vol_compression = float(std_1m / std_15m) if std_15m > 1e-12 else None
        else:
            vol_compression = None

        # 5. unique_traders_growth (NULL if tick-only stream without trader IDs)
        u1 = win_stats[1]["uniq_traders"]
        u5 = win_stats[5]["uniq_traders"]
        if u1 is not None and u5 is not None:
            prior_u_rate = max(0.0, float(u5 - u1) / 4.0)
            unique_traders_growth: float | None = float((u1 - prior_u_rate) / (prior_u_rate + 1.0))
        else:
            unique_traders_growth = None

        # 6. amm_reserve_absorption (from reserve snapshots <= t0 if present, else signed SOL ratio)
        res_entry = res_grouped.get((mint, regime))
        if res_entry is not None:
            rts, rsol = res_entry
            r_end = int(np.searchsorted(rts, t0_s, side="right"))
            r_start = int(np.searchsorted(rts[:r_end], t0_s - 300.0, side="left"))
            if r_end > r_start:
                res_0 = float(rsol[r_start])
                res_now = float(rsol[r_end - 1])
                amm_reserve_absorption = float((res_now - res_0) / max(res_0, 1e-9))
            else:
                tot5 = float(win_stats[5]["total_sol"])
                amm_reserve_absorption = float(net_sol_inflow_5m / tot5) if tot5 > 0 else 0.0
        else:
            tot5 = float(win_stats[5]["total_sol"])
            amm_reserve_absorption = float(net_sol_inflow_5m / tot5) if tot5 > 0 else 0.0

        # 7. trend_consistency (causal trend.py style on 1m bars <= t0)
        trend_consistency, trend_slope_log = compute_trend_consistency(bars_1m)

        feature_rows.append(
            {
                "mint": mint,
                "market_regime": regime,
                "t0_s": t0_s,
                "t0": datetime.fromtimestamp(t0_s, tz=UTC),
                "dataset_mode": effective_mode,
                "empty_bar_ratio_15s": empty_15s,
                "empty_bar_ratio_1m": empty_1m,
                "empty_bar_ratio_5m": empty_5m,
                "trades_1m": win_stats[1]["trades"],
                "trades_5m": win_stats[5]["trades"],
                "trades_10m": win_stats[10]["trades"],
                "trades_15m": win_stats[15]["trades"],
                "trades_30m": win_stats[30]["trades"],
                "net_sol_inflow_1m": win_stats[1]["net_sol"],
                "net_sol_inflow_5m": net_sol_inflow_5m,
                "net_sol_inflow_10m": win_stats[10]["net_sol"],
                "net_sol_inflow_15m": win_stats[15]["net_sol"],
                "net_sol_inflow_30m": win_stats[30]["net_sol"],
                "buyer_acceleration": buyer_acceleration,
                "net_sol_inflow": net_sol_inflow_5m,
                "higher_lows_score": hl_score,
                "higher_lows_pivots": hl_pivot_count,
                "volatility_compression": vol_compression,
                "unique_traders_growth": unique_traders_growth,
                "amm_reserve_absorption": amm_reserve_absorption,
                "trend_consistency": trend_consistency,
                "trend_slope_log": trend_slope_log,
            }
        )

    excluded_pct = (100.0 * excluded_incomplete / total_cand) if total_cand > 0 else 0.0
    return pl.DataFrame(feature_rows, infer_schema_length=None), excluded_pct


def _token_cluster_bootstrap(
    df: pl.DataFrame,
    *,
    iterations: int,
    seed: int,
) -> dict[str, Any]:
    """Token-level cluster bootstrap 95% confidence intervals (never row-level!)."""
    if df.is_empty():
        return {
            "n_episodes": 0,
            "n_mints": 0,
            "mean_exec_ret": None,
            "exec_ret_ci_low": None,
            "exec_ret_ci_high": None,
            "pump50_rate": None,
            "pump50_ci_low": None,
            "pump50_ci_high": None,
        }

    # Aggregate to per-mint averages first so each independent token gets equal cluster weight
    per_mint = df.group_by("mint").agg(
        pl.col("executable_net_return").mean().alias("m_exec_ret"),
        pl.col("pump_50").cast(pl.Float64).mean().alias("m_pump50"),
    )
    rets = per_mint.get_column("m_exec_ret").to_numpy()
    p50s = per_mint.get_column("m_pump50").to_numpy()
    n_mints = len(rets)
    n_episodes = int(df.height)

    mean_ret = float(np.mean(rets))
    mean_p50 = float(np.mean(p50s))

    if n_mints < 2:
        return {
            "n_episodes": n_episodes,
            "n_mints": n_mints,
            "mean_exec_ret": mean_ret,
            "exec_ret_ci_low": mean_ret,
            "exec_ret_ci_high": mean_ret,
            "pump50_rate": mean_p50,
            "pump50_ci_low": mean_p50,
            "pump50_ci_high": mean_p50,
        }

    rng = np.random.default_rng(seed)
    idx_matrix = rng.integers(0, n_mints, size=(iterations, n_mints))
    boot_rets = np.mean(rets[idx_matrix], axis=1)
    boot_p50s = np.mean(p50s[idx_matrix], axis=1)

    return {
        "n_episodes": n_episodes,
        "n_mints": n_mints,
        "mean_exec_ret": mean_ret,
        "exec_ret_ci_low": float(np.percentile(boot_rets, 2.5)),
        "exec_ret_ci_high": float(np.percentile(boot_rets, 97.5)),
        "pump50_rate": mean_p50,
        "pump50_ci_low": float(np.percentile(boot_p50s, 2.5)),
        "pump50_ci_high": float(np.percentile(boot_p50s, 97.5)),
    }


def _is_test_mint(mint: str, seed: int) -> bool:
    digest = hashlib.sha256(f"{seed}:{mint}".encode()).digest()
    return (digest[0] % 2) == 1


def _col_mean_float(df: pl.DataFrame, col: str) -> float | None:
    if df.is_empty() or col not in df.columns:
        return None
    s = df.get_column(col).drop_nulls().cast(pl.Float64, strict=False)
    if s.is_empty():
        return None
    val = s.mean()
    return float(val) if isinstance(val, (int, float)) else None


def evaluate_hypotheses(
    joined_df: pl.DataFrame,
    *,
    config: ResearchConfig | None = None,
    primary_horizon_min: int = 15,
    dataset_mode: str = "LIVE",
) -> pl.DataFrame:
    """Evaluate all 7 Section 13.1 hypotheses + composite using non-ML causal splits."""
    cfg = config or ResearchConfig()
    if joined_df.is_empty():
        return pl.DataFrame()

    horizon = (
        primary_horizon_min
        if primary_horizon_min in cfg.outcome_horizons_min
        else cfg.outcome_horizons_min[0]
    )
    base_df = joined_df.filter(
        (pl.col("horizon_min") == horizon)
        & (pl.col("label_status") == "VALID")
        & (~pl.col("has_incomplete_data"))
        & pl.col("executable_net_return").is_not_null()
    )
    if base_df.is_empty():
        return pl.DataFrame()

    # Define rule-based hypothesis masks (zero ML)
    h1 = pl.col("buyer_acceleration") > 0.25
    h2 = pl.col("net_sol_inflow") > 0.50
    h3 = pl.col("higher_lows_score").is_not_null() & (pl.col("higher_lows_score") >= 0.50)
    h4 = pl.col("volatility_compression").is_not_null() & (pl.col("volatility_compression") < 0.75)
    h5 = pl.col("unique_traders_growth").is_not_null() & (pl.col("unique_traders_growth") > 0.20)
    h6 = pl.col("amm_reserve_absorption") > 0.15
    h7 = (
        pl.col("trend_consistency").is_not_null()
        & (pl.col("trend_consistency") >= 0.66)
        & (pl.col("trend_slope_log") > 0.0)
    )
    comp_score = (
        h1.cast(pl.Int8)
        + h2.cast(pl.Int8)
        + h3.cast(pl.Int8)
        + h4.cast(pl.Int8)
        + h5.fill_null(False).cast(pl.Int8)
        + h6.cast(pl.Int8)
        + h7.cast(pl.Int8)
    )

    hypotheses: list[tuple[str, pl.Expr]] = [
        ("H1_buyer_acceleration", h1),
        ("H2_net_sol_inflow", h2),
        ("H3_higher_lows_score", h3),
        ("H4_volatility_compression", h4),
        ("H5_unique_traders_growth", h5),
        ("H6_amm_reserve_absorption", h6),
        ("H7_trend_consistency", h7),
        ("H_COMPOSITE_GE_3_OF_7", comp_score >= 3),
    ]

    report_rows: list[dict[str, Any]] = []
    regimes = sorted({str(r) for r in base_df.get_column("market_regime").unique().to_list()})

    for regime in regimes:
        reg_df = base_df.filter(pl.col("market_regime") == regime).sort("t0_s")
        baseline = _token_cluster_bootstrap(
            reg_df,
            iterations=cfg.bootstrap_iterations,
            seed=cfg.random_seed,
        )

        # Chronological split boundary (60% / 40%)
        t0_vals = reg_df.get_column("t0_s").to_numpy()
        chrono_cutoff = float(np.percentile(t0_vals, 60.0)) if len(t0_vals) > 1 else float(t0_vals[0])

        # Precompute token-disjoint mask
        test_mints = {
            str(m)
            for m in reg_df.get_column("mint").unique().to_list()
            if _is_test_mint(str(m), cfg.random_seed)
        }

        for h_name, h_expr in hypotheses:
            matched = reg_df.filter(h_expr)
            stats = _token_cluster_bootstrap(
                matched,
                iterations=cfg.bootstrap_iterations,
                seed=cfg.random_seed + 1,
            )

            # 1. Token-disjoint split
            disc_df = matched.filter(~pl.col("mint").is_in(list(test_mints)))
            hold_df = matched.filter(pl.col("mint").is_in(list(test_mints)))
            disc_ret = _col_mean_float(disc_df, "executable_net_return")
            hold_ret = _col_mean_float(hold_df, "executable_net_return")

            # 2. Chronological split
            early_df = matched.filter(pl.col("t0_s") <= chrono_cutoff)
            late_df = matched.filter(pl.col("t0_s") > chrono_cutoff)
            early_ret = _col_mean_float(early_df, "executable_net_return")
            late_ret = _col_mean_float(late_df, "executable_net_return")

            # 3. 3-fold expanding walk-forward (token-disjoint between prior train & test fold)
            wf_rets: list[float] = []
            if matched.height >= 6:
                q_edges = np.quantile(matched.get_column("t0_s").to_numpy(), [0.0, 0.33, 0.66, 1.0])
                for f_idx in range(1, 3):
                    train_mints_fold = set(
                        str(m)
                        for m in matched.filter(pl.col("t0_s") <= float(q_edges[f_idx]))
                        .get_column("mint")
                        .unique()
                        .to_list()
                    )
                    oos_fold = matched.filter(
                        (pl.col("t0_s") > float(q_edges[f_idx]))
                        & (pl.col("t0_s") <= float(q_edges[f_idx + 1]))
                        & (~pl.col("mint").is_in(list(train_mints_fold)))
                    )
                    val = _col_mean_float(oos_fold, "executable_net_return")
                    if val is not None:
                        wf_rets.append(val)
            wf_oos_mean = float(np.mean(wf_rets)) if wf_rets else None
            wf_pos_folds = sum(1 for r in wf_rets if r > 0.0)

            # Honest verdict logic — never claim edge if CI overlaps baseline or BACKFILL/MOCK
            ci_low = stats["exec_ret_ci_low"]
            base_ci_high = baseline["exec_ret_ci_high"]
            n_mints = int(stats["n_mints"])

            if dataset_mode.startswith("BACKFILL") or dataset_mode.startswith("MOCK"):
                verdict = f"NO_EDGE_{dataset_mode}"
            elif n_mints < 30:
                verdict = "INSUFFICIENT_SAMPLE"
            elif (
                ci_low is not None
                and base_ci_high is not None
                and ci_low > base_ci_high
                and ci_low > 0.0
                and hold_ret is not None
                and hold_ret > 0.0
                and late_ret is not None
                and late_ret > 0.0
            ):
                verdict = "EDGE_CANDIDATE_VALIDATED"
            else:
                verdict = "NO_VALIDATED_EDGE"

            mtm_mean = _col_mean_float(matched, "ret_end")

            report_rows.append(
                {
                    "market_regime": regime,
                    "horizon_min": horizon,
                    "hypothesis": h_name,
                    "n_episodes": stats["n_episodes"],
                    "n_mints": n_mints,
                    "mean_mtm_ret": mtm_mean,
                    "mean_exec_net_ret": stats["mean_exec_ret"],
                    "exec_ret_ci_low": ci_low,
                    "exec_ret_ci_high": stats["exec_ret_ci_high"],
                    "pump50_rate": stats["pump50_rate"],
                    "pump50_ci_low": stats["pump50_ci_low"],
                    "pump50_ci_high": stats["pump50_ci_high"],
                    "baseline_mean_exec_ret": baseline["mean_exec_ret"],
                    "baseline_ci_low": baseline["exec_ret_ci_low"],
                    "baseline_ci_high": base_ci_high,
                    "baseline_pump50_rate": baseline["pump50_rate"],
                    "token_disjoint_disc_ret": disc_ret,
                    "token_disjoint_test_ret": hold_ret,
                    "chrono_early_ret": early_ret,
                    "chrono_late_ret": late_ret,
                    "walk_forward_oos_mean_ret": wf_oos_mean,
                    "walk_forward_pos_folds": wf_pos_folds,
                    "walk_forward_total_folds": len(wf_rets),
                    "dataset_mode": dataset_mode,
                    "verdict": verdict,
                }
            )

    return pl.DataFrame(report_rows, infer_schema_length=None)


def _render_research_summary_md(
    *,
    dataset_mode: str,
    dataset_warning: str | None,
    excluded_incomplete_pct: float,
    total_candidates: int,
    valid_episodes: int,
    features_df: pl.DataFrame,
    cohort_stats_df: pl.DataFrame,
    pattern_df: pl.DataFrame,
    coverage_summary: dict[str, Any],
) -> str:
    """Render honest Polish/English engineering report (`research_summary.md`)."""
    lines: list[str] = [
        "# ALPHA SCALPER V2.1 — Stage 0 Research Summary",
        "",
        f"- **Generated UTC:** `{datetime.now(UTC).isoformat()}`",
        f"- **Dataset Mode:** `{dataset_mode}`",
        f"- **Candidates Evaluated:** `{total_candidates}`",
        f"- **Valid Canonical Episodes (after deduplication & Fail-Closed):** `{valid_episodes}`",
        f"- **Excluded Incomplete / Gapped / Truncated Windows:** `{excluded_incomplete_pct:.2f}%`",
        "",
    ]

    if dataset_warning:
        lines.extend(
            [
                "> **TIMESTAMP / SOURCE WARNING:**",
                f"> {dataset_warning}",
                "",
            ]
        )

    lines.extend(
        [
            "## 1. Market Coverage & Timestamp Integrity",
            "",
            f"- Observed swaps: `{coverage_summary.get('observed_swaps', 0)}`",
            f"- Observed launches: `{coverage_summary.get('observed_launches', 0)}` "
            f"(ref: `{coverage_summary.get('reference_launches_count')}`, "
            f"coverage: `{coverage_summary.get('launch_coverage_pct')}`%)",
            f"- Observed migrations: `{coverage_summary.get('observed_migrations', 0)}` "
            f"(ref: `{coverage_summary.get('reference_migrations_count')}`, "
            f"coverage: `{coverage_summary.get('migration_coverage_pct')}`%)",
            f"- `LOG_TRUNCATED` events: `{coverage_summary.get('log_truncated_count', 0)}`",
            f"- Gapped slot records: `{coverage_summary.get('gapped_slot_records', 0)}` "
            f"(missing slots total: `{coverage_summary.get('missing_slots_total', 0)}`)",
            f"- Bonding Curve events: `{coverage_summary.get('bonding_curve_events', 0)}` | "
            f"PumpSwap AMM events: `{coverage_summary.get('pumpswap_amm_events', 0)}`",
            "",
        ]
    )

    if not features_df.is_empty():
        eb15 = _col_mean_float(features_df, "empty_bar_ratio_15s") or 0.0
        eb1m = _col_mean_float(features_df, "empty_bar_ratio_1m") or 0.0
        eb5m = _col_mean_float(features_df, "empty_bar_ratio_5m") or 0.0
        lines.extend(
            [
                "## 2. Bar Sparsity (`empty_bar_ratio`)",
                "",
                f"- Mean `empty_bar_ratio_15s`: `{eb15:.1%}`",
                f"- Mean `empty_bar_ratio_1m`: `{eb1m:.1%}`",
                f"- Mean `empty_bar_ratio_5m`: `{eb5m:.1%}`",
                "",
            ]
        )

    lines.append("## 3. Cohort Summary (Mark-to-Market vs Executable Net Return)")
    lines.append("")
    if cohort_stats_df.is_empty():
        lines.append("_No valid cohort episodes available._")
    else:
        lines.append(
            "| Cohort | Regime | Curve Band | Horizon (m) | Episodes | Mints | Median MTM | Median Exec Net |"
        )
        lines.append("|---|---|---|---:|---:|---:|---:|---:|")
        for r in cohort_stats_df.head(30).iter_rows(named=True):
            mtm = f"{r['median_mtm_ret']:+.2%}" if r["median_mtm_ret"] is not None else "n/a"
            exe = f"{r['median_exec_net_ret']:+.2%}" if r["median_exec_net_ret"] is not None else "n/a"
            lines.append(
                f"| {r['cohort_name']} | {r['market_regime']} | {r['curve_band']} | "
                f"{r['horizon_min']} | {r['episode_count']} | {r['distinct_mints']} | {mtm} | {exe} |"
            )
    lines.append("")

    lines.append("## 4. Pattern Hypothesis Validation (Zero ML, Token-Level Bootstrap 95% CI)")
    lines.append("")
    if pattern_df.is_empty():
        lines.append("_No hypothesis evaluations available._")
    else:
        lines.append(
            "| Regime | Hypothesis | Mints | Mean Exec Net | 95% CI | Baseline CI | Verdict |"
        )
        lines.append("|---|---|---:|---:|---|---|---|")
        for r in pattern_df.iter_rows(named=True):
            m_ret = f"{r['mean_exec_net_ret']:+.2%}" if r["mean_exec_net_ret"] is not None else "n/a"
            ci = (
                f"[{r['exec_ret_ci_low']:+.2%}, {r['exec_ret_ci_high']:+.2%}]"
                if r["exec_ret_ci_low"] is not None and r["exec_ret_ci_high"] is not None
                else "n/a"
            )
            bci = (
                f"[{r['baseline_ci_low']:+.2%}, {r['baseline_ci_high']:+.2%}]"
                if r["baseline_ci_low"] is not None and r["baseline_ci_high"] is not None
                else "n/a"
            )
            lines.append(
                f"| {r['market_regime']} | {r['hypothesis']} | {r['n_mints']} | "
                f"{m_ret} | {ci} | {bci} | `{r['verdict']}` |"
            )

    lines.extend(
        [
            "",
            "## 5. Honest Engineering Conclusions",
            "",
            "- Stage 0 enforces strict causal separation (`features <= t0`, `outcomes >= t0 + delay`) "
            "and never merges Bonding Curve and PumpSwap AMM price series.",
            "- No pattern is promoted as an alpha edge unless its token-level 95% CI clears both 0% net "
            "executable return and the matched random-entry baseline on verified `LIVE` data.",
        ]
    )
    return "\n".join(lines) + "\n"


def _write_dashboard_state(
    *,
    output_dir: Path,
    dataset_mode: str,
    dataset_warning: str | None,
    excluded_incomplete_pct: float,
    coverage_summary: dict[str, Any],
    features_df: pl.DataFrame,
    cohort_stats_df: pl.DataFrame,
    pattern_df: pl.DataFrame,
) -> None:
    """Emit JSON snapshot for `dashboard/index.html` alongside the 6 required artifacts."""
    import json

    empty_ratios = {
        "15s": _col_mean_float(features_df, "empty_bar_ratio_15s"),
        "1m": _col_mean_float(features_df, "empty_bar_ratio_1m"),
        "5m": _col_mean_float(features_df, "empty_bar_ratio_5m"),
    }
    state = {
        "stage": 0,
        "trading_enabled": False,
        "signing_enabled": False,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "dataset_mode": dataset_mode,
        "dataset_warning": dataset_warning,
        "excluded_incomplete_pct": round(excluded_incomplete_pct, 4),
        "empty_bar_ratios": empty_ratios,
        "coverage": coverage_summary,
        "cohort_stats": cohort_stats_df.to_dicts() if not cohort_stats_df.is_empty() else [],
        "pattern_report": pattern_df.to_dicts() if not pattern_df.is_empty() else [],
    }
    (output_dir / "dashboard_state.json").write_text(
        json.dumps(state, indent=2, default=str),
        encoding="utf-8",
    )


def run_research_pipeline(
    *,
    swaps_df: pl.DataFrame,
    candidates_df: pl.DataFrame,
    reserves_df: pl.DataFrame | None = None,
    tokens_df: pl.DataFrame | None = None,
    lifecycle_df: pl.DataFrame | None = None,
    gaps_df: pl.DataFrame | None = None,
    reference_counts: ReferenceCoverageCounts | None = None,
    jupiter_model: JupiterImpactModel | None = None,
    config: ResearchConfig | None = None,
    lifecycle_config: LifecycleConfig | None = None,
    dataset_mode: str | None = None,
    output_dir: Path | None = None,
) -> ResearchArtifacts:
    """Execute end-to-end Stage 0 Polars + DuckDB research pipeline and write all 6 artifacts."""
    cfg = config or ResearchConfig()
    out_dir = output_dir or cfg.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    _, effective_mode, dataset_warning = resolve_causal_timestamps(swaps_df, dataset_mode=dataset_mode)

    features_df, excluded_incomplete_pct = build_features_dataset(
        swaps_df=swaps_df,
        candidates_df=candidates_df,
        reserves_df=reserves_df,
        config=cfg,
        dataset_mode=dataset_mode,
    )

    # Filter candidates to those that passed Fail-Closed feature construction
    if not features_df.is_empty():
        valid_cand = features_df.select(["mint", "market_regime", "t0_s", "t0"])
    else:
        valid_cand = candidates_df.head(0)

    labels_raw_df = label_outcomes(
        swaps_df=swaps_df,
        candidates_df=valid_cand,
        config=cfg,
        reserves_df=reserves_df,
        lifecycle_df=lifecycle_df,
        jupiter_model=jupiter_model,
        dataset_mode=dataset_mode,
    )

    cohorts_df = assign_cohorts(
        labels_raw_df,
        reserves_df=reserves_df,
        tokens_df=tokens_df,
        lifecycle_df=lifecycle_df,
        lifecycle_config=lifecycle_config,
    )
    cohort_stats_df = build_cohort_stats(cohorts_df)

    # Join causal features with deduplicated canonical episode outcomes via DuckDB
    if not features_df.is_empty() and not cohorts_df.is_empty():
        joined_df = duckdb_query_polars(
            {"feat_tbl": features_df, "coh_tbl": cohorts_df},
            """
            SELECT
                c.*,
                f.empty_bar_ratio_15s,
                f.empty_bar_ratio_1m,
                f.empty_bar_ratio_5m,
                f.trades_1m,
                f.trades_5m,
                f.trades_10m,
                f.trades_15m,
                f.trades_30m,
                f.net_sol_inflow_1m,
                f.net_sol_inflow_5m,
                f.net_sol_inflow_10m,
                f.net_sol_inflow_15m,
                f.net_sol_inflow_30m,
                f.buyer_acceleration,
                f.net_sol_inflow,
                f.higher_lows_score,
                f.higher_lows_pivots,
                f.volatility_compression,
                f.unique_traders_growth,
                f.amm_reserve_absorption,
                f.trend_consistency,
                f.trend_slope_log
            FROM coh_tbl c
            INNER JOIN feat_tbl f
                ON c.mint = f.mint
                AND c.market_regime = f.market_regime
                AND ABS(c.t0_s - f.t0_s) < 1e-6
            """,
        )
    else:
        joined_df = pl.DataFrame()

    pattern_df = evaluate_hypotheses(
        joined_df,
        config=cfg,
        dataset_mode=effective_mode,
    )

    coverage_df, coverage_summary = build_coverage_report(
        swaps_df=swaps_df,
        tokens_df=tokens_df,
        lifecycle_df=lifecycle_df,
        gaps_df=gaps_df,
        reference_counts=reference_counts,
    )

    cohort_stats_path = out_dir / "cohort_stats.parquet"
    features_dataset_path = out_dir / "features_dataset.parquet"
    outcome_labels_path = out_dir / "outcome_labels.parquet"
    pattern_report_path = out_dir / "pattern_report.csv"
    coverage_report_path = out_dir / "coverage_report.csv"
    research_summary_path = out_dir / "research_summary.md"

    cohort_stats_df.write_parquet(cohort_stats_path)
    features_df.write_parquet(features_dataset_path)
    cohorts_df.write_parquet(outcome_labels_path)
    pattern_df.write_csv(pattern_report_path)
    coverage_df.write_csv(coverage_report_path)

    valid_episodes_count = (
        int(cohorts_df.filter(pl.col("label_status") == "VALID").get_column("episode_id").n_unique())
        if not cohorts_df.is_empty() and "episode_id" in cohorts_df.columns
        else 0
    )

    summary_md = _render_research_summary_md(
        dataset_mode=effective_mode,
        dataset_warning=dataset_warning,
        excluded_incomplete_pct=excluded_incomplete_pct,
        total_candidates=int(candidates_df.height),
        valid_episodes=valid_episodes_count,
        features_df=features_df,
        cohort_stats_df=cohort_stats_df,
        pattern_df=pattern_df,
        coverage_summary=coverage_summary,
    )
    research_summary_path.write_text(summary_md, encoding="utf-8")

    _write_dashboard_state(
        output_dir=out_dir,
        dataset_mode=effective_mode,
        dataset_warning=dataset_warning,
        excluded_incomplete_pct=excluded_incomplete_pct,
        coverage_summary=coverage_summary,
        features_df=features_df,
        cohort_stats_df=cohort_stats_df,
        pattern_df=pattern_df,
    )

    return ResearchArtifacts(
        output_dir=out_dir,
        cohort_stats_path=cohort_stats_path,
        features_dataset_path=features_dataset_path,
        outcome_labels_path=outcome_labels_path,
        pattern_report_path=pattern_report_path,
        coverage_report_path=coverage_report_path,
        research_summary_path=research_summary_path,
        dataset_mode=effective_mode,
        dataset_warning=dataset_warning,
        excluded_incomplete_pct=excluded_incomplete_pct,
        total_candidates=int(candidates_df.height),
        valid_episodes=valid_episodes_count,
    )


def build_default_candidates(
    swaps_df: pl.DataFrame,
    *,
    step_seconds: float = 300.0,
    min_age_seconds: float = 120.0,
    dataset_mode: str | None = None,
) -> pl.DataFrame:
    """Derive deterministic candidate `(mint, market_regime, t0)` evaluation grid per regime."""
    norm, _, _ = resolve_causal_timestamps(swaps_df, dataset_mode=dataset_mode)
    if norm.is_empty():
        return pl.DataFrame()
    regime_col = "market_regime" if "market_regime" in norm.columns else "market_type"
    grouped = norm.group_by(["mint", regime_col]).agg(
        pl.col("causal_ts_s").min().alias("min_ts"),
        pl.col("causal_ts_s").max().alias("max_ts"),
    )
    rows: list[dict[str, Any]] = []
    for row in grouped.iter_rows(named=True):
        mint = str(row["mint"])
        regime = str(row[regime_col])
        t_start = float(row["min_ts"]) + min_age_seconds
        t_end = float(row["max_ts"]) - 60.0
        cur = t_start
        while cur <= t_end:
            rows.append(
                {
                    "mint": mint,
                    "market_regime": regime,
                    "t0_s": cur,
                    "t0": datetime.fromtimestamp(cur, tz=UTC),
                }
            )
            cur += step_seconds
    return pl.DataFrame(rows, infer_schema_length=None) if rows else pl.DataFrame()
