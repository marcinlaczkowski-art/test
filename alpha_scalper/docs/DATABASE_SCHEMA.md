# ALPHA SCALPER V2.1 — Database Schema & Storage Sizing

`alpha_scalper` persists market data in an isolated **PostgreSQL 16 + TimescaleDB 2.17.2** instance (`timescale/timescaledb:2.17.2-pg16`), with **Redis 7.4.1** serving as an internal-only hot cache. All database sessions force `TZ=UTC` and `PGTZ=UTC`.

---

## 1. Stage 0 Tables Overview

### Core Ingestion & Deduplication

| Table | Type | Partition Key | Purpose |
| --- | --- | --- | --- |
| `raw_events` | TimescaleDB Hypertable | `ts_recv` | Immutable audit log of every raw provider message (`JSONB payload`, `payload_hash`, `provider`, `ingest_mode`, `decoder_version`) |
| `event_keys` | **Plain PostgreSQL Table** | *(none — global PK)* | Global cross-provider idempotency registry (`event_key`, `signature`, `instruction_index`, `inner_instruction_index`, `event_index`, `first_seen_at`, `first_provider`, `dedup_confidence`) |
| `chain_events` | TimescaleDB Hypertable | `ts_recv` | Canonical deduplicated blockchain events with 4-tuple ordering, `program_id`, `ts_chain`, `ts_recv`, `availability_ts`, `data_quality`, `raw_payload_reference` |

### Why `event_keys` Is a Plain PostgreSQL Table (Not a Hypertable)

TimescaleDB enforces a structural rule: **every `PRIMARY KEY` or `UNIQUE` constraint on a hypertable must include the hypertable's time-partitioning column** (`ts_recv`).

However, the same on-chain swap or lifecycle event can arrive from multiple providers (`helius_ws`, `pumpportal`, `rpc_backfill`, `legacy_tar`) at different `ts_recv` timestamps—including hours or days apart during backfill. If `event_keys` were a hypertable partitioned by `ts_recv`, a uniqueness constraint on `(event_key, ts_recv)` would **fail to prevent duplicates** across chunks.

Keeping `event_keys` as a compact **plain PostgreSQL table** with `PRIMARY KEY (event_key)` guarantees:
1. **Global `O(1)` B-tree idempotency** (`INSERT ... ON CONFLICT (event_key) DO NOTHING`) across all providers and all historical/live time windows.
2. **Explicit deduplication confidence tracking** (`DedupConfidence`: `EXACT_4TUPLE`, `SIGNATURE_EVENT_INDEX`, `API_ORDINAL_SURROGATE`, `PAYLOAD_HASH_SURROGATE`).
3. **Small footprint** (stores keys + short metadata only, never raw JSONB payloads).

---

### Normalized Domain Tables

| Table | Type | Key Columns & Invariants |
| --- | --- | --- |
| `tokens` | Plain PostgreSQL Table | `mint` (PK), `creator`, `name`, `symbol`, `decimals`, `token_program`, `creation_signature`, `created_at_chain`, `first_seen_recv`, `current_market_state` (`MarketState`), `reached_20pct_curve`, `is_non_standard_curve` |
| `market_instances` | Plain PostgreSQL Table | `market_id` (PK), `mint`, `market_type` (`PUMP_BONDING_CURVE`, `PUMP_NON_STANDARD_CURVE`, `PUMPSWAP_AMM`, `METEORA_*`, `RAYDIUM_*`, `EXTERNAL_UNKNOWN`), `pool_address`, `bonding_curve_address`, `base_mint`, `quote_mint`, `start_slot`, `end_slot`, `start_time`, `end_time`, `status`, `program_version`, `is_verified_pool` |
| `market_lifecycle_events` | TimescaleDB Hypertable | `mint`, `old_state`, `new_state`, `slot`, `ts_chain`, `ts_recv`, `reason`, `migration_signature`, `bonding_curve_progress_pct`, `ingest_mode` |
| `swap_events` | TimescaleDB Hypertable | `signature`, `event_key`, `mint`, `market_id`, `market_type`, `pool_address`, `program_id`, `instruction_type`, `side` (`BUY`/`SELL`), `quote_mint`, `quote_decimals`, `token_decimals`, `quote_amount_raw` (`BIGINT` >= 0), `quote_amount_ui` (`NUMERIC`), `token_amount_raw` (`BIGINT` >= 0), `token_amount_ui` (`NUMERIC`), `sol_equivalent_ui`, `price`, `price_in_sol`, `trader`, `trader_api`, `lp_fee_bps`, `protocol_fee_bps`, `ts_chain`, `ts_recv`, `availability_ts`, `slot`, `decoder_version`, `commitment`, `ingest_mode`, `data_quality` |
| `reserve_snapshots` | TimescaleDB Hypertable | `market_id`, `market_type`, `mint`, `pool_address`, `slot`, `ts_chain`, `ts_recv`, `quote_mint`, `real_sol_reserves`, `virtual_sol_reserves`, `token_reserves`, `virtual_token_reserves`, `supply_raw`, `bonding_curve_progress_pct`, `is_non_standard_curve`, `snapshot_type`, `reconstruction_status`, `decoder_version`, `ingest_mode` |

---

### Telemetry, Quality & Governance Tables

| Table | Type | Purpose |
| --- | --- | --- |
| `collector_sessions` | Plain PostgreSQL Table | Checkpoint & telemetry per collector run (`session_id`, `provider`, `started_at`, `ended_at`, `last_slot`, `last_signature`, `last_event_ts`, `status`, `received_events`, `persisted_events`, `recovered_events`, `dropped_events`) |
| `coverage_gaps` | Plain PostgreSQL Table | Detected slot/time gaps (`gap_id`, `provider`, `start_slot`, `end_slot`, `detected_at`, `recovery_status`: `GAP_DETECTED` / `RECOVERED` / `PARTIAL` / `UNRECOVERABLE`, `recovered_at`, `details`) |
| `data_quality_events` | TimescaleDB Hypertable | Structured anomaly log (`event_type`, `severity`, `provider`, `mint`, `slot`, `ts_recv`, `details`) |
| `program_versions` | Plain PostgreSQL Table | Versioned IDL & decoder registry (`program_id`, `version`, `idl_hash`, `effective_from`, `effective_to`, `verified_at`, `source_documentation`, `decoder_status`) |

---

### Stage 1+ Reserved Tables (Not Active in Stage 0)

Reserved by schema architecture for future post-Stage-0 research/paper-execution promotion (never populated with live orders in Stage 0):
- `feature_snapshots` — persisted point-in-time feature vectors keyed by `(mint, market_id, availability_ts)`.
- `signal_evaluations` — offline/paper hypothesis evaluations with `ts_signal` and zero-look-ahead audit trail.
- `simulated_orders` — Stage 1+ paper/execution simulation records (`ts_exec_*` remains strictly `NULL` in Stage 0).

---

## 2. TimescaleDB Compression, Retention & Disk Sizing Math

### Full-Program Firehose Sizing (~33,754 tx/min)

Empirical measurement on Solana mainnet shows `PUMP_PROGRAM` emits approximately **33,754 transactions/minute** (~562.6 tx/sec):

- **Daily event count:** `33,754 * 60 * 24 = 48,605,760` transactions/day (~48.6M tx/day).
- **Raw JSONB (`raw_events`) uncompressed size:** At ~1.5 KB to 2.5 KB per raw RPC/WS JSON message plus row/index overhead, storing the entire unfiltered firehose uncompressed requires **~73 GB to 122 GB per day**.
- **Normalized rows (`chain_events`, `swap_events`, `reserve_snapshots`) uncompressed:** ~300–500 bytes/row -> **~15 GB to 24 GB per day** if every program swap is persisted.
- **TimescaleDB columnar compression (`RAW_EVENTS_COMPRESS_DAYS = 1`):** Compressing chunks older than 1 day typically yields ~8x–12x reduction on repetitive JSONB/base58 columns -> **~7 GB to 14 GB/day** compressed for `raw_events`, and **~1.5 GB to 3 GB/day** compressed for normalized tables.
- **Retention separation (`RAW_EVENTS_RETENTION_DAYS = 14`):**
  - `raw_events` drops chunks older than **14 days** via TimescaleDB retention policy (`~100–200 GB` steady-state ceiling if full firehose were active).
  - Normalized **`swap_events`** and **`reserve_snapshots`** are **retained long-term** (no 14-day drop) so multi-month out-of-time research remains reproducible without bloating disk with raw JSONB blobs.

### Why Stage 0 Enforces Conservative Defaults on the Co-Located VPS

Because the shared VPS holds a **15 GiB free disk gate** (`alpha_deploy.yml`) and `timescaledb` has a `768 MiB` container memory cap:
1. `HELIUS_WS_PROGRAM_SUBSCRIBE_ENABLED` defaults to **`false`** (collector tracks scoped/watched mints + PumpPortal creations/migrations rather than writing 48.6M raw JSONB payloads/day to the co-located VPS).
2. `RAW_EVENTS_COMPRESS_DAYS = 1` and `RAW_EVENTS_RETENTION_DAYS = 14` bound raw payload growth automatically.
3. `MIN_FREE_DISK_MB = 4096` and `MAX_SPOOL_DISK_MB = 1024` prevent disk exhaustion from spooling or uncompacted WAL segments.
