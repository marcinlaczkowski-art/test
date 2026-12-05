"""Polars + DuckDB Stage 0 Quant Research Engine for ALPHA SCALPER V2.1."""

from research.cohort_builder import (
    ALL_COHORTS,
    CURVE_BANDS,
    assign_cohorts,
    build_cohort_stats,
    classify_curve_band,
    deduplicate_episodes,
)
from research.export_dataset import ExportResult, export_research_bundle
from research.market_coverage_report import (
    ReferenceCoverageCounts,
    build_coverage_report,
    load_reference_counts,
)
from research.outcome_labels import (
    JupiterImpactModel,
    constant_product_buy_impact,
    constant_product_sell_impact,
    label_outcomes,
    resolve_causal_timestamps,
    simulate_executable_roundtrip,
    summarize_outcomes_by_regime_duckdb,
)
from research.pattern_discovery import (
    ResearchArtifacts,
    build_causal_bars,
    build_default_candidates,
    build_features_dataset,
    compute_higher_lows_score,
    compute_trend_consistency,
    evaluate_hypotheses,
    run_research_pipeline,
    zigzag_pivots,
)

__all__ = [
    "ALL_COHORTS",
    "CURVE_BANDS",
    "ExportResult",
    "JupiterImpactModel",
    "ReferenceCoverageCounts",
    "ResearchArtifacts",
    "assign_cohorts",
    "build_causal_bars",
    "build_cohort_stats",
    "build_coverage_report",
    "build_default_candidates",
    "build_features_dataset",
    "classify_curve_band",
    "compute_higher_lows_score",
    "compute_trend_consistency",
    "constant_product_buy_impact",
    "constant_product_sell_impact",
    "deduplicate_episodes",
    "evaluate_hypotheses",
    "export_research_bundle",
    "label_outcomes",
    "load_reference_counts",
    "resolve_causal_timestamps",
    "run_research_pipeline",
    "simulate_executable_roundtrip",
    "summarize_outcomes_by_regime_duckdb",
    "zigzag_pivots",
]
