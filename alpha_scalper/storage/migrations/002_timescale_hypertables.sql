-- ============================================================================
-- ALPHA SCALPER V2.1 — Stage 0: TimescaleDB Hypertables, Compression & Retention
-- Idempotent across community/Apache builds on timescale/timescaledb:2.17.2-pg16.
-- ============================================================================

SELECT create_hypertable(
    'raw_events',
    'ts_recv',
    chunk_time_interval => INTERVAL '6 hours',
    if_not_exists => TRUE
);

SELECT create_hypertable(
    'chain_events',
    'ts_recv',
    chunk_time_interval => INTERVAL '1 day',
    if_not_exists => TRUE
);

SELECT create_hypertable(
    'market_lifecycle_events',
    'ts_recv',
    chunk_time_interval => INTERVAL '1 day',
    if_not_exists => TRUE
);

SELECT create_hypertable(
    'swap_events',
    'ts_recv',
    chunk_time_interval => INTERVAL '6 hours',
    if_not_exists => TRUE
);

SELECT create_hypertable(
    'reserve_snapshots',
    'ts_recv',
    chunk_time_interval => INTERVAL '6 hours',
    if_not_exists => TRUE
);

-- Compression & retention on raw_events (1 day compression, 14 day retention)
DO $$
BEGIN
    ALTER TABLE raw_events SET (
        timescaledb.compress,
        timescaledb.compress_segmentby = 'provider,event_type',
        timescaledb.compress_orderby = 'ts_recv DESC'
    );
    PERFORM add_compression_policy('raw_events', INTERVAL '1 day', if_not_exists => TRUE);
    PERFORM add_retention_policy('raw_events', INTERVAL '14 days', if_not_exists => TRUE);
EXCEPTION
    WHEN OTHERS THEN
        RAISE NOTICE 'Skipping raw_events Timescale policy: %', SQLERRM;
END
$$;

-- Compression on swap_events (7 days)
DO $$
BEGIN
    ALTER TABLE swap_events SET (
        timescaledb.compress,
        timescaledb.compress_segmentby = 'mint,market_type',
        timescaledb.compress_orderby = 'ts_recv DESC'
    );
    PERFORM add_compression_policy('swap_events', INTERVAL '7 days', if_not_exists => TRUE);
EXCEPTION
    WHEN OTHERS THEN
        RAISE NOTICE 'Skipping swap_events compression policy: %', SQLERRM;
END
$$;

-- Compression on reserve_snapshots (7 days)
DO $$
BEGIN
    ALTER TABLE reserve_snapshots SET (
        timescaledb.compress,
        timescaledb.compress_segmentby = 'mint,market_type',
        timescaledb.compress_orderby = 'ts_recv DESC'
    );
    PERFORM add_compression_policy('reserve_snapshots', INTERVAL '7 days', if_not_exists => TRUE);
EXCEPTION
    WHEN OTHERS THEN
        RAISE NOTICE 'Skipping reserve_snapshots compression policy: %', SQLERRM;
END
$$;

-- Compression on chain_events (7 days)
DO $$
BEGIN
    ALTER TABLE chain_events SET (
        timescaledb.compress,
        timescaledb.compress_segmentby = 'program_id,event_type',
        timescaledb.compress_orderby = 'ts_recv DESC'
    );
    PERFORM add_compression_policy('chain_events', INTERVAL '7 days', if_not_exists => TRUE);
EXCEPTION
    WHEN OTHERS THEN
        RAISE NOTICE 'Skipping chain_events compression policy: %', SQLERRM;
END
$$;
