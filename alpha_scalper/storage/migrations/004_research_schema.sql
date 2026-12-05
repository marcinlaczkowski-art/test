-- ============================================================================
-- ALPHA SCALPER V2.1 — Stage 0: Research Outputs & Migration Tracking Schema
-- ============================================================================

CREATE TABLE IF NOT EXISTS schema_migrations (
    filename TEXT PRIMARY KEY,
    checksum TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS research_runs (
    run_id TEXT PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ,
    status TEXT NOT NULL,
    sample_start TIMESTAMPTZ,
    sample_end TIMESTAMPTZ,
    total_tokens INT NOT NULL DEFAULT 0,
    total_events BIGINT NOT NULL DEFAULT 0,
    config_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    artifact_dir TEXT
);

CREATE TABLE IF NOT EXISTS research_cohort_summary (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES research_runs(run_id) ON DELETE CASCADE,
    cohort_name TEXT NOT NULL,
    market_type TEXT NOT NULL,
    window_label TEXT NOT NULL,
    horizon_min INT NOT NULL,
    sample_count INT NOT NULL DEFAULT 0,
    hit_rate NUMERIC(10,6),
    mean_return_pct NUMERIC(12,6),
    median_return_pct NUMERIC(12,6),
    ci_low_pct NUMERIC(12,6),
    ci_high_pct NUMERIC(12,6),
    net_expectancy_sol NUMERIC(18,9),
    metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, cohort_name, market_type, window_label, horizon_min)
);

CREATE INDEX IF NOT EXISTS idx_research_runs_started_at
    ON research_runs (started_at DESC);

CREATE INDEX IF NOT EXISTS idx_research_cohort_run_id
    ON research_cohort_summary (run_id);
