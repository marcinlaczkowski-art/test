-- ============================================================================
-- ALPHA SCALPER V2.1 — Stage 0: Initial PostgreSQL + TimescaleDB Schema
-- All tables are idempotent (`IF NOT EXISTS`) and safe for repeated execution.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;

-- ----------------------------------------------------------------------------
-- Section 10 & 11.2: Global Deduplication Key Registry (Plain PostgreSQL Table)
-- MUST remain a plain PostgreSQL table because TimescaleDB hypertables require
-- partitioning columns (`ts_recv`) in every UNIQUE / PRIMARY KEY index.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS event_keys (
    event_key TEXT PRIMARY KEY,
    signature TEXT NOT NULL,
    instruction_index INT NULL,
    inner_instruction_index INT NULL,
    event_index INT NULL,
    first_seen_at TIMESTAMPTZ NOT NULL,
    first_provider TEXT NOT NULL,
    dedup_confidence TEXT NOT NULL
);

-- ----------------------------------------------------------------------------
-- Section 11.3: Token Registry
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tokens (
    mint TEXT PRIMARY KEY,
    creator TEXT,
    name TEXT,
    symbol TEXT,
    decimals SMALLINT NOT NULL DEFAULT 6,
    token_program TEXT,
    creation_signature TEXT,
    created_at_chain TIMESTAMPTZ,
    first_seen_recv TIMESTAMPTZ NOT NULL,
    metadata_uri TEXT,
    token_version TEXT NOT NULL,
    current_market_state TEXT NOT NULL,
    reached_20pct_curve BOOLEAN NOT NULL DEFAULT FALSE,
    is_non_standard_curve BOOLEAN NOT NULL DEFAULT FALSE
);

-- ----------------------------------------------------------------------------
-- Section 11.4: Market Instances (Bonding Curve vs PumpSwap strictly separate)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS market_instances (
    market_id TEXT PRIMARY KEY,
    mint TEXT NOT NULL,
    market_type TEXT NOT NULL,
    pool_address TEXT,
    bonding_curve_address TEXT,
    base_mint TEXT NOT NULL,
    quote_mint TEXT NOT NULL,
    start_slot BIGINT,
    end_slot BIGINT,
    start_time TIMESTAMPTZ NOT NULL,
    end_time TIMESTAMPTZ,
    status TEXT NOT NULL,
    program_version TEXT NOT NULL,
    is_verified_pool BOOLEAN NOT NULL DEFAULT TRUE
);

-- ----------------------------------------------------------------------------
-- Section 11.7: Collector Sessions, Coverage Gaps, Data Quality, Program Versions
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS collector_sessions (
    session_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    last_slot BIGINT,
    last_signature TEXT,
    last_event_ts TIMESTAMPTZ,
    status TEXT NOT NULL,
    received_events BIGINT NOT NULL DEFAULT 0,
    persisted_events BIGINT NOT NULL DEFAULT 0,
    recovered_events BIGINT NOT NULL DEFAULT 0,
    dropped_events BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS coverage_gaps (
    gap_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    start_slot BIGINT,
    end_slot BIGINT,
    detected_at TIMESTAMPTZ NOT NULL,
    recovery_status TEXT NOT NULL,
    recovered_at TIMESTAMPTZ,
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS data_quality_events (
    id BIGSERIAL PRIMARY KEY,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    provider TEXT NOT NULL,
    mint TEXT,
    slot BIGINT,
    ts_recv TIMESTAMPTZ NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS program_versions (
    program_id TEXT NOT NULL,
    version TEXT NOT NULL,
    idl_hash TEXT NOT NULL,
    effective_from TIMESTAMPTZ NOT NULL,
    effective_to TIMESTAMPTZ,
    verified_at TIMESTAMPTZ NOT NULL,
    source_documentation TEXT NOT NULL,
    decoder_status TEXT NOT NULL,
    PRIMARY KEY (program_id, version)
);

-- ----------------------------------------------------------------------------
-- Hypertable Base Tables (converted via create_hypertable in 002)
-- ----------------------------------------------------------------------------

-- Section 11.1: Raw provider payloads (append-only audit trail)
CREATE TABLE IF NOT EXISTS raw_events (
    id TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_message_id TEXT,
    event_type TEXT NOT NULL,
    payload JSONB NOT NULL,
    payload_hash TEXT NOT NULL,
    ts_recv TIMESTAMPTZ NOT NULL,
    ts_published TIMESTAMPTZ,
    slot BIGINT,
    signature TEXT,
    commitment TEXT NOT NULL,
    ingest_mode TEXT NOT NULL,
    collector_instance_id TEXT NOT NULL,
    decoder_version TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (id, ts_recv)
);

-- Section 11.2: Canonical decoded blockchain events
CREATE TABLE IF NOT EXISTS chain_events (
    event_key TEXT NOT NULL,
    signature TEXT NOT NULL,
    slot BIGINT,
    tx_index INT,
    instruction_index INT,
    inner_instruction_index INT,
    event_index INT,
    program_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    ts_chain TIMESTAMPTZ,
    ts_recv TIMESTAMPTZ NOT NULL,
    commitment TEXT NOT NULL,
    ingest_mode TEXT NOT NULL,
    data_quality TEXT NOT NULL DEFAULT 'CLEAN',
    availability_ts TIMESTAMPTZ,
    process_monotonic_ns BIGINT NOT NULL DEFAULT 0,
    collector_instance_id TEXT NOT NULL DEFAULT 'alpha-collector-01',
    boot_id TEXT NOT NULL DEFAULT 'boot-0',
    raw_payload_reference TEXT NOT NULL,
    PRIMARY KEY (event_key, ts_recv)
);

-- Section 11.4: Market lifecycle transitions
CREATE TABLE IF NOT EXISTS market_lifecycle_events (
    mint TEXT NOT NULL,
    old_state TEXT NOT NULL,
    new_state TEXT NOT NULL,
    slot BIGINT,
    ts_chain TIMESTAMPTZ,
    ts_recv TIMESTAMPTZ NOT NULL,
    reason TEXT NOT NULL,
    migration_signature TEXT,
    bonding_curve_progress_pct NUMERIC(10,4),
    ingest_mode TEXT NOT NULL DEFAULT 'LIVE'
);

-- Section 11.5: Normalized swap events (exact integer raw amounts + dual traders)
CREATE TABLE IF NOT EXISTS swap_events (
    signature TEXT NOT NULL,
    event_key TEXT NOT NULL,
    mint TEXT NOT NULL,
    market_id TEXT NOT NULL,
    market_type TEXT NOT NULL,
    pool_address TEXT NOT NULL,
    program_id TEXT NOT NULL,
    instruction_type TEXT NOT NULL,
    side TEXT NOT NULL,
    quote_mint TEXT NOT NULL,
    quote_decimals SMALLINT NOT NULL DEFAULT 9,
    token_decimals SMALLINT NOT NULL DEFAULT 6,
    quote_amount_raw NUMERIC(39,0) NOT NULL,
    quote_amount_ui NUMERIC(38,12) NOT NULL,
    token_amount_raw NUMERIC(39,0) NOT NULL,
    token_amount_ui NUMERIC(38,12) NOT NULL,
    sol_equivalent_ui NUMERIC(38,12),
    price NUMERIC(38,18) NOT NULL,
    price_in_sol NUMERIC(38,18),
    trader TEXT,
    trader_api TEXT,
    lp_fee_bps INT,
    protocol_fee_bps INT,
    ts_chain TIMESTAMPTZ,
    ts_recv TIMESTAMPTZ NOT NULL,
    availability_ts TIMESTAMPTZ,
    slot BIGINT,
    decoder_version TEXT NOT NULL,
    commitment TEXT NOT NULL,
    ingest_mode TEXT NOT NULL,
    data_quality TEXT NOT NULL DEFAULT 'CLEAN',
    PRIMARY KEY (event_key, ts_recv)
);

-- Section 11.6: Per-transaction / account-update reserve snapshots
CREATE TABLE IF NOT EXISTS reserve_snapshots (
    market_id TEXT NOT NULL,
    market_type TEXT NOT NULL,
    mint TEXT NOT NULL,
    pool_address TEXT NOT NULL,
    slot BIGINT,
    ts_chain TIMESTAMPTZ,
    ts_recv TIMESTAMPTZ NOT NULL,
    quote_mint TEXT NOT NULL,
    real_sol_reserves NUMERIC(39,0),
    virtual_sol_reserves NUMERIC(39,0),
    token_reserves NUMERIC(39,0) NOT NULL,
    virtual_token_reserves NUMERIC(39,0),
    supply_raw NUMERIC(39,0),
    bonding_curve_progress_pct NUMERIC(10,4),
    is_non_standard_curve BOOLEAN NOT NULL DEFAULT FALSE,
    snapshot_type TEXT NOT NULL,
    reconstruction_status TEXT NOT NULL,
    decoder_version TEXT NOT NULL,
    ingest_mode TEXT NOT NULL DEFAULT 'LIVE'
);

-- ============================================================================
-- Section 11.8: Stage 1+ Reserved Placeholder Tables (UNUSED IN STAGE 0)
-- Created solely to reserve schema namespace for future wallet intelligence,
-- feature store, signal generation, and Stage 2+ execution auditing.
-- ============================================================================

-- Stage 1+ reserved schema (unused in Stage 0)
CREATE TABLE IF NOT EXISTS wallets (
    wallet_address TEXT PRIMARY KEY,
    first_seen_at TIMESTAMPTZ,
    last_seen_at TIMESTAMPTZ,
    labels JSONB NOT NULL DEFAULT '{}'::jsonb,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- Stage 1+ reserved schema (unused in Stage 0)
CREATE TABLE IF NOT EXISTS wallet_relationships (
    id BIGSERIAL PRIMARY KEY,
    source_wallet TEXT NOT NULL,
    target_wallet TEXT NOT NULL,
    relationship_type TEXT NOT NULL,
    confidence NUMERIC(6,4),
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- Stage 1+ reserved schema (unused in Stage 0)
CREATE TABLE IF NOT EXISTS features (
    id BIGSERIAL PRIMARY KEY,
    mint TEXT NOT NULL,
    market_id TEXT,
    feature_set TEXT NOT NULL,
    feature_version TEXT NOT NULL,
    availability_ts TIMESTAMPTZ NOT NULL,
    values JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Stage 1+ reserved schema (unused in Stage 0)
CREATE TABLE IF NOT EXISTS signals (
    signal_id TEXT PRIMARY KEY,
    mint TEXT NOT NULL,
    market_id TEXT,
    strategy_id TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    ts_signal TIMESTAMPTZ NOT NULL,
    availability_ts TIMESTAMPTZ NOT NULL,
    score NUMERIC(12,6),
    payload JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- Stage 1+ reserved schema (unused in Stage 0)
CREATE TABLE IF NOT EXISTS trades (
    trade_id TEXT PRIMARY KEY,
    signal_id TEXT,
    mint TEXT NOT NULL,
    market_id TEXT,
    side TEXT NOT NULL,
    mode TEXT NOT NULL,
    ts_exec_submit TIMESTAMPTZ,
    ts_exec_landed TIMESTAMPTZ,
    ts_exec_finalized TIMESTAMPTZ,
    quote_amount_raw NUMERIC(39,0),
    token_amount_raw NUMERIC(39,0),
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);
