"""Canonical episode deduplication & 9-cohort classification (Section 13.6).

Prevents counting repeated ticks of a single pump as N independent successes by
collapsing contiguous candidate timestamps within `episode_gap_s` into one canonical
episode per `(mint, market_regime)` using the earliest causal tick (zero hindsight).
"""

from __future__ import annotations

from typing import Any

import polars as pl

from config.settings import LifecycleConfig
from data.models import MarketState, MarketType
from research.outcome_labels import duckdb_query_polars

ALL_COHORTS: tuple[str, ...] = (
    "SUCCESS_50",
    "SUCCESS_100",
    "SUCCESS_300",
    "FAILED_BREAKOUT",
    "DUMP",
    "STAGNATION",
    "BELOW_20_PERCENT",
    "MIGRATED",
    "NON_MIGRATED",
)

CURVE_BANDS: tuple[str, ...] = (
    "BELOW_20",
    "TRANSITION_20_25",
    "PRIMARY_25_85",
    "LATE_85_100",
    "NON_STANDARD_CURVE",
    "PUMPSWAP_AMM",
    "UNKNOWN_CURVE_PROGRESS",
)


def classify_curve_band(
    *,
    market_regime: str,
    progress_pct: float | None,
    is_non_standard_curve: bool = False,
    lifecycle_config: LifecycleConfig | None = None,
) -> str:
    """Assign bonding curve band or separate PumpSwap AMM regime."""
    if market_regime == MarketType.PUMPSWAP_AMM.value:
        return "PUMPSWAP_AMM"
    if is_non_standard_curve or market_regime == MarketType.PUMP_NON_STANDARD_CURVE.value:
        return "NON_STANDARD_CURVE"
    if progress_pct is None:
        return "UNKNOWN_CURVE_PROGRESS"

    cfg = lifecycle_config or LifecycleConfig()
    t20 = float(cfg.analytic_curve_20pct_threshold)
    pmin = float(cfg.primary_band_min_pct)
    pmax = float(cfg.primary_band_max_pct)

    if progress_pct < t20:
        return "BELOW_20"
    if progress_pct < pmin:
        return "TRANSITION_20_25"
    if progress_pct < pmax:
        return "PRIMARY_25_85"
    return "LATE_85_100"


def deduplicate_episodes(
    labels_df: pl.DataFrame,
    *,
    episode_gap_s: float = 900.0,
) -> pl.DataFrame:
    """Collapse repeated candidate ticks of the same pump into canonical episodes.

    For each `(mint, market_regime, horizon_min)`, sorts ascending by `t0_s` and
    starts a new `episode_id` only when `t0_s - prev_t0_s > episode_gap_s`.
    Selects the earliest causal tick per episode so one pump is never counted as
    multiple independent successes.
    """
    if labels_df.is_empty():
        return labels_df

    sorted_df = labels_df.sort(["mint", "market_regime", "horizon_min", "t0_s"])
    rows_out: list[dict[str, Any]] = []
    last_t0_by_key: dict[tuple[str, str, int], float] = {}
    seq_by_key: dict[tuple[str, str, int], int] = {}
    seen_episodes: set[tuple[str, str, int, int]] = set()

    for row in sorted_df.iter_rows(named=True):
        mint = str(row["mint"])
        regime = str(row["market_regime"])
        horizon = int(row["horizon_min"])
        t0_s = float(row["t0_s"])
        key = (mint, regime, horizon)

        prev_t0 = last_t0_by_key.get(key)
        if prev_t0 is None or (t0_s - prev_t0) > episode_gap_s:
            seq = seq_by_key.get(key, 0) + 1
            seq_by_key[key] = seq
        else:
            seq = seq_by_key[key]
        last_t0_by_key[key] = t0_s

        ep_key = (mint, regime, horizon, seq)
        if ep_key in seen_episodes:
            continue
        seen_episodes.add(ep_key)

        row_copy = dict(row)
        row_copy["episode_seq"] = seq
        row_copy["episode_id"] = f"{mint}:{regime}:h{horizon}:ep{seq}"
        rows_out.append(row_copy)

    return pl.DataFrame(rows_out, infer_schema_length=None)


def _extract_token_context(
    reserves_df: pl.DataFrame | None,
    tokens_df: pl.DataFrame | None,
    lifecycle_df: pl.DataFrame | None,
    dataset_mode: str,
) -> tuple[dict[tuple[str, str], list[tuple[float, float | None, bool]]], set[str], set[str]]:
    """Build causal curve progress lookup, non-standard mint set, and migrated mint set."""
    progress_by_key: dict[tuple[str, str], list[tuple[float, float | None, bool]]] = {}
    non_std_mints: set[str] = set()
    migrated_mints: set[str] = set()

    if tokens_df is not None and not tokens_df.is_empty():
        for row in tokens_df.iter_rows(named=True):
            mint = str(row["mint"])
            if bool(row.get("is_non_standard_curve", False)):
                non_std_mints.add(mint)
            if str(row.get("current_market_state", "")) == MarketState.GRADUATED.value:
                migrated_mints.add(mint)

    if lifecycle_df is not None and not lifecycle_df.is_empty():
        for row in lifecycle_df.iter_rows(named=True):
            if str(row.get("new_state", "")) == MarketState.GRADUATED.value:
                migrated_mints.add(str(row["mint"]))

    if reserves_df is not None and not reserves_df.is_empty():
        ts_col = "ts_chain" if dataset_mode.startswith("BACKFILL") else (
            "ts_recv" if "ts_recv" in reserves_df.columns else "ts_chain"
        )
        if "availability_ts" in reserves_df.columns and dataset_mode == "LIVE":
            ts_col = "availability_ts"

        df = reserves_df.clone()
        if "market_regime" not in df.columns and "market_type" in df.columns:
            df = df.with_columns(pl.col("market_type").cast(pl.Utf8).alias("market_regime"))

        df = df.with_columns(
            (pl.col(ts_col).cast(pl.Datetime("us", "UTC")).dt.epoch("us").cast(pl.Float64) / 1e6).alias(
                "_ts_s"
            )
        ).filter(pl.col("_ts_s").is_not_null())
        df = df.sort(["mint", "market_regime", "_ts_s"])

        for row in df.iter_rows(named=True):
            mint = str(row["mint"])
            regime = str(row["market_regime"])
            ts_s = float(row["_ts_s"])
            prog_raw = row.get("bonding_curve_progress_pct")
            prog = float(prog_raw) if prog_raw is not None else None
            is_ns = bool(row.get("is_non_standard_curve", False))
            if is_ns:
                non_std_mints.add(mint)
            progress_by_key.setdefault((mint, regime), []).append((ts_s, prog, is_ns))

    return progress_by_key, non_std_mints, migrated_mints


def _latest_progress_before_t0(
    entries: list[tuple[float, float | None, bool]],
    t0_s: float,
) -> tuple[float | None, bool]:
    """Return latest `(bonding_curve_progress_pct, is_non_standard)` strictly `<= t0_s`."""
    best_prog: float | None = None
    best_ns = False
    for ts_s, prog, is_ns in entries:
        if ts_s > t0_s:
            break
        if prog is not None:
            best_prog = prog
        if is_ns:
            best_ns = True
    return best_prog, best_ns


def assign_cohorts(
    labels_df: pl.DataFrame,
    *,
    reserves_df: pl.DataFrame | None = None,
    tokens_df: pl.DataFrame | None = None,
    lifecycle_df: pl.DataFrame | None = None,
    lifecycle_config: LifecycleConfig | None = None,
    episode_gap_s: float = 900.0,
) -> pl.DataFrame:
    """Deduplicate episodes and assign all 9 Section 13.6 cohorts + curve bands."""
    if labels_df.is_empty():
        return pl.DataFrame()

    episodes = deduplicate_episodes(labels_df, episode_gap_s=episode_gap_s)
    dataset_mode = str(episodes.get_column("dataset_mode")[0]) if "dataset_mode" in episodes.columns else "LIVE"

    progress_by_key, non_std_mints, migrated_mints = _extract_token_context(
        reserves_df=reserves_df,
        tokens_df=tokens_df,
        lifecycle_df=lifecycle_df,
        dataset_mode=dataset_mode,
    )
    # Also detect PumpSwap presence in labels_df as evidence of migration
    if MarketType.PUMPSWAP_AMM.value in set(episodes.get_column("market_regime").to_list()):
        ps_mints = (
            episodes.filter(pl.col("market_regime") == MarketType.PUMPSWAP_AMM.value)
            .get_column("mint")
            .unique()
            .to_list()
        )
        migrated_mints.update(str(m) for m in ps_mints)

    lc_cfg = lifecycle_config or LifecycleConfig()
    t20 = float(lc_cfg.analytic_curve_20pct_threshold)

    enriched: list[dict[str, Any]] = []
    for row in episodes.iter_rows(named=True):
        mint = str(row["mint"])
        regime = str(row["market_regime"])
        t0_s = float(row["t0_s"])

        prog_entries = progress_by_key.get((mint, regime), [])
        prog_pct, row_ns = _latest_progress_before_t0(prog_entries, t0_s)
        is_ns = row_ns or (mint in non_std_mints)

        curve_band = classify_curve_band(
            market_regime=regime,
            progress_pct=prog_pct,
            is_non_standard_curve=is_ns,
            lifecycle_config=lc_cfg,
        )

        is_s300 = bool(row.get("pump_300", False))
        is_s100 = bool(row.get("pump_100", False))
        is_s50 = bool(row.get("pump_50", False))
        is_fb = bool(row.get("failed_breakout", False))
        is_dump = bool(row.get("dump", False))
        is_stag = bool(row.get("stagnation", False))
        is_below_20 = bool(
            regime == MarketType.PUMP_BONDING_CURVE.value and prog_pct is not None and prog_pct < t20
        )
        is_migrated = bool(row.get("migration", False) or (mint in migrated_mints))
        is_non_migrated = not is_migrated

        if is_s300:
            primary = "SUCCESS_300"
        elif is_s100:
            primary = "SUCCESS_100"
        elif is_s50:
            primary = "SUCCESS_50"
        elif is_fb:
            primary = "FAILED_BREAKOUT"
        elif is_dump:
            primary = "DUMP"
        elif is_stag:
            primary = "STAGNATION"
        elif is_below_20:
            primary = "BELOW_20_PERCENT"
        elif is_migrated:
            primary = "MIGRATED"
        else:
            primary = "NON_MIGRATED"

        enriched.append(
            {
                **row,
                "curve_progress_at_t0_pct": prog_pct,
                "is_non_standard_curve": is_ns,
                "curve_band": curve_band,
                "primary_cohort": primary,
                "COHORT_SUCCESS_50": is_s50,
                "COHORT_SUCCESS_100": is_s100,
                "COHORT_SUCCESS_300": is_s300,
                "COHORT_FAILED_BREAKOUT": is_fb,
                "COHORT_DUMP": is_dump,
                "COHORT_STAGNATION": is_stag,
                "COHORT_BELOW_20_PERCENT": is_below_20,
                "COHORT_MIGRATED": is_migrated,
                "COHORT_NON_MIGRATED": is_non_migrated,
            }
        )

    return pl.DataFrame(enriched, infer_schema_length=None)


def build_cohort_stats(cohorts_df: pl.DataFrame) -> pl.DataFrame:
    """Aggregate episode counts and return stats across all 9 cohorts and curve bands using DuckDB."""
    if cohorts_df.is_empty():
        return pl.DataFrame(
            schema={
                "cohort_name": pl.Utf8,
                "market_regime": pl.Utf8,
                "curve_band": pl.Utf8,
                "horizon_min": pl.Int64,
                "episode_count": pl.Int64,
                "distinct_mints": pl.Int64,
                "mean_mtm_ret": pl.Float64,
                "median_mtm_ret": pl.Float64,
                "mean_exec_net_ret": pl.Float64,
                "median_exec_net_ret": pl.Float64,
                "median_mfe": pl.Float64,
                "median_mae": pl.Float64,
                "median_giveback_ratio": pl.Float64,
                "median_price_impact_pct": pl.Float64,
            }
        )

    valid_df = cohorts_df.filter(pl.col("label_status") == "VALID")
    if valid_df.is_empty():
        return pl.DataFrame()

    union_parts = [
        f"""
        SELECT
            '{cohort}' AS cohort_name,
            market_regime,
            curve_band,
            horizon_min,
            COUNT(*) AS episode_count,
            COUNT(DISTINCT mint) AS distinct_mints,
            AVG(ret_end) AS mean_mtm_ret,
            MEDIAN(ret_end) AS median_mtm_ret,
            AVG(executable_net_return) AS mean_exec_net_ret,
            MEDIAN(executable_net_return) AS median_exec_net_ret,
            MEDIAN(mfe) AS median_mfe,
            MEDIAN(mae) AS median_mae,
            MEDIAN(giveback_ratio) AS median_giveback_ratio,
            MEDIAN(price_impact_pct) AS median_price_impact_pct
        FROM ep_tbl
        WHERE COHORT_{cohort} = TRUE
        GROUP BY market_regime, curve_band, horizon_min
        """
        for cohort in ALL_COHORTS
    ]
    sql = " UNION ALL ".join(union_parts) + " ORDER BY cohort_name, market_regime, curve_band, horizon_min"
    return duckdb_query_polars({"ep_tbl": valid_df}, sql)
