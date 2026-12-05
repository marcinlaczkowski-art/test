-- ============================================================================
-- ALPHA SCALPER V2.1 — Stage 0: Section 11.9 Required Indexes
-- ============================================================================

-- 1. (mint, ts_recv DESC)
CREATE INDEX IF NOT EXISTS idx_swap_events_mint_ts_recv
    ON swap_events (mint, ts_recv DESC);

CREATE INDEX IF NOT EXISTS idx_reserve_snapshots_mint_ts_recv
    ON reserve_snapshots (mint, ts_recv DESC);

CREATE INDEX IF NOT EXISTS idx_market_lifecycle_mint_ts_recv
    ON market_lifecycle_events (mint, ts_recv DESC);

-- 2. (pool_address, ts_recv DESC)
CREATE INDEX IF NOT EXISTS idx_swap_events_pool_ts_recv
    ON swap_events (pool_address, ts_recv DESC);

CREATE INDEX IF NOT EXISTS idx_reserve_snapshots_pool_ts_recv
    ON reserve_snapshots (pool_address, ts_recv DESC);

-- 3. (signature)
CREATE INDEX IF NOT EXISTS idx_raw_events_signature
    ON raw_events (signature);

CREATE INDEX IF NOT EXISTS idx_chain_events_signature
    ON chain_events (signature);

CREATE INDEX IF NOT EXISTS idx_swap_events_signature
    ON swap_events (signature);

-- 4. (slot)
CREATE INDEX IF NOT EXISTS idx_raw_events_slot
    ON raw_events (slot);

CREATE INDEX IF NOT EXISTS idx_chain_events_slot
    ON chain_events (slot);

CREATE INDEX IF NOT EXISTS idx_swap_events_slot
    ON swap_events (slot);

CREATE INDEX IF NOT EXISTS idx_reserve_snapshots_slot
    ON reserve_snapshots (slot);

-- 5. (event_type, ts_recv DESC)
CREATE INDEX IF NOT EXISTS idx_raw_events_event_type_ts_recv
    ON raw_events (event_type, ts_recv DESC);

CREATE INDEX IF NOT EXISTS idx_chain_events_event_type_ts_recv
    ON chain_events (event_type, ts_recv DESC);

CREATE INDEX IF NOT EXISTS idx_data_quality_events_type_ts_recv
    ON data_quality_events (event_type, ts_recv DESC);

-- 6. (provider, ts_recv DESC)
CREATE INDEX IF NOT EXISTS idx_raw_events_provider_ts_recv
    ON raw_events (provider, ts_recv DESC);

CREATE INDEX IF NOT EXISTS idx_data_quality_events_provider_ts_recv
    ON data_quality_events (provider, ts_recv DESC);

-- 7. (market_id, ts_recv DESC)
CREATE INDEX IF NOT EXISTS idx_swap_events_market_id_ts_recv
    ON swap_events (market_id, ts_recv DESC);

CREATE INDEX IF NOT EXISTS idx_reserve_snapshots_market_id_ts_recv
    ON reserve_snapshots (market_id, ts_recv DESC);

-- 8. (current_market_state) and (new_state, ts_recv DESC)
CREATE INDEX IF NOT EXISTS idx_tokens_current_market_state
    ON tokens (current_market_state);

CREATE INDEX IF NOT EXISTS idx_market_lifecycle_new_state_ts_recv
    ON market_lifecycle_events (new_state, ts_recv DESC);

-- 9. (creator)
CREATE INDEX IF NOT EXISTS idx_tokens_creator
    ON tokens (creator);

-- Supporting operational lookup indexes
CREATE INDEX IF NOT EXISTS idx_swap_events_event_key
    ON swap_events (event_key);

CREATE INDEX IF NOT EXISTS idx_market_instances_mint_status
    ON market_instances (mint, status);

CREATE INDEX IF NOT EXISTS idx_collector_sessions_provider_started
    ON collector_sessions (provider, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_coverage_gaps_status_detected
    ON coverage_gaps (recovery_status, detected_at DESC);
