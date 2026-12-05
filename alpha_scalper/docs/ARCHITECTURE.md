# ALPHA SCALPER V2.1 — Stage 0 Architecture

## 1. Stage 0 Mission & Hard Safety Locks

Stage 0 is strictly a **read-only market data foundation and quantitative research engine** for Solana Pump.fun and PumpSwap. It does **not** hold wallet keys, construct transactions, sign messages, or submit orders.

Hard locks enforced in depth across code and infrastructure:

1. **Module-level constants (`alpha_scalper/__init__.py`):**
   - `STAGE = 0`
   - `TRADING_CAPABLE = False`
   - `SIGNING_CAPABLE = False`
2. **Pydantic Settings validators (`alpha_scalper/config/settings.py`):**
   - `Settings.TRADING_ENABLED` (`_lock_stage0_no_trading`) and `Settings.SIGNING_ENABLED` raise `ValueError("STAGE_0_HARD_LOCK: ...")` if any truthy value is supplied.
   - `Settings._validate_stage0_invariants` re-checks both flags after model construction.
   - `SolanaRpcConfig._forbid_direct_pumpfun_api` blocks direct calls to `frontend-api-v3.pump.fun`.
   - `LifecycleConfig._enforce_full_observation` enforces `observe_from_creation = True`.
   - `TimestampConfig._forbid_synthetic_availability` blocks `allow_synthetic_availability_ts = True`.
   - `LoggingConfig._enforce_secret_masking` blocks disabling `SecretMaskingFilter`.
3. **Dependency exclusion (`alpha_scalper/pyproject.toml`):**
   - No Solana signing libraries (`pynacl`, `solders`, `solana-py` signer modules) are installed in Stage 0.
4. **Container & Compose isolation (`alpha_scalper/Dockerfile`, `alpha_scalper/docker-compose.yml`):**
   - `ENV TRADING_ENABLED=false` and `SIGNING_ENABLED=false`.
   - Non-root UID `10001` (`alphascalper`), zero key volumes mounted.

---

## 2. Modular Stage 0 Dataflow

```mermaid
flowchart TD
    subgraph External["External & Local Read-Only Sources"]
        LS["Helius LaserStream / Yellowstone gRPC<br/>(NOT_VERIFIED / BLOCKED without Business/Pro plan)"]
        HWS["Helius WebSocket logsSubscribe<br/>(PUMP_PROGRAM & PUMPSWAP_PROGRAM)"]
        PP["PumpPortal WebSocket<br/>(subscribeNewToken / subscribeMigration)"]
        RPC["Solana RPC Backfill<br/>(getSignaturesForAddress / getTransaction)"]
        PFP["Shared pfproxy (max 0.5 RPS)<br/>(never direct frontend-api-v3.pump.fun)"]
        ARC["Daily Tar Exports (.tar.gz)<br/>(ingest_mode = BACKFILL)"]
    end

    subgraph Ingestion["Stage 0 Ingestion & Normalization"]
        ADP["Source Adapters + MOCK Generator"]
        TSENV["TimestampEnvelope (17 fields, UTC)<br/>+ CanonicalEventKey (4-tuple / surrogate)"]
        DEC["Versioned Program Decoders<br/>(Pump.fun Curve / PumpSwap / DataQualityFlag)"]
        SPOOL["Durable Disk Spool<br/>(WAL segments, fsync_every_n=50, max 1024 MB)"]
    end

    subgraph Storage["Isolated Persistence (alpha_scalper_net)"]
        PG["TimescaleDB (PostgreSQL 16)<br/>raw_events, event_keys, chain_events,<br/>tokens, market_instances, swap_events,<br/>reserve_snapshots, telemetry"]
        RD["Redis 7.4 (Internal Only)<br/>Hot state, watchlists, session heartbeats"]
    end

    subgraph Research["Zero-Look-Ahead Research Engine"]
        LC["Lifecycle State Machine<br/>(UNKNOWN -> BONDING_CURVE -> GRADUATED -> INACTIVE)"]
        CB["Cohort Builder & Bar Aggregator<br/>(15s, 60s, 300s; availability_ts <= T)"]
        OUT["Outcome Labeler & Execution Simulator<br/>(MFE/MAE vs Executable Return, 3s delay, fees)"]
        EXP["Parquet / JSON / DuckDB / Polars Reports"]
    end

    LS -. "MOCK / Future" .-> ADP
    HWS --> ADP
    PP --> ADP
    RPC --> ADP
    PFP --> ADP
    ARC --> ADP

    ADP --> TSENV --> DEC
    DEC --> SPOOL
    SPOOL --> PG
    DEC --> PG
    DEC --> RD

    PG --> LC --> CB --> OUT --> EXP
```

---

## 3. Package & Module Isolation

`alpha_scalper/` is completely decoupled from `PUMPFUN_ALPHA_RESEARCH_V2_2/` so that legacy paper/live bots and their 250-test suite remain untouched:

- `alpha_scalper/config/`: Pydantic v2 settings, secret masking, Stage 0 hard locks (`settings.py`).
- `alpha_scalper/data/`: Canonical domain models (`models.py`), program discriminators, decoders, and market-state schemas.
- `alpha_scalper/storage/`: Idempotent SQL migrations, TimescaleDB hypertable policies, asyncpg writer, Redis hot cache, durable disk spool.
- `alpha_scalper/infrastructure/`: Source adapters (Helius WS, LaserStream stub/mock, PumpPortal WS, Solana RPC backfill, rate-limited `pfproxy` client, legacy archive importer), connection healthchecks.
- `alpha_scalper/research/`: Zero-look-ahead cohort builder, feature computation, outcome taxonomy, execution cost/delay simulator, bootstrap confidence intervals.
- `alpha_scalper/scripts/`: Operational CLIs (`initialize_db.py`, `check_connections.py`).

---

## 4. VPS Co-Location & Resource Isolation

`alpha_scalper` is designed to co-exist safely alongside the existing `/opt/pumpfun` stack on the same VPS without interfering with `/opt/pumpfun` or `/opt/pumpfun-data`.

### Baseline VPS Measurement & Co-Location Budgets

| Stack | Host Path | Compose Project | Containers / Limits | Measured Baseline / Cap |
| --- | --- | --- | --- | --- |
| Legacy `pumpfun` | `/opt/pumpfun` | default (`pumpfun`) | 16 `pumpfun-*` containers | `924.5 MiB` RSS measured / `2,432 MiB` configured `mem_limit` |
| `alpha_scalper` Stage 0 | `/opt/alpha_scalper` | `alpha_scalper` | `timescaledb` (`768m`, `0.8` CPU), `redis` (`128m`, `0.2` CPU), `collector` (`384m`, `0.5` CPU) | `1,280 MiB` (`1.5` CPU) max configured `mem_limit` |

### Hard Pre-Flight Resource Gate

Before starting TimescaleDB, Redis, and Collector on the VPS, `.github/workflows/alpha_deploy.yml` enforces a non-negotiable host resource gate:

- **Available host RAM:** `>= 1536 MiB` (`free -m` available column).
- **Free disk space on `/opt`:** `>= 15 GiB` (`15360 MiB`).

If either threshold fails, deployment aborts **before** touching containers with:

```text
BLOCKED_INSUFFICIENT_VPS_RESOURCES
```

### Network & Port Isolation

- **Compose project name:** `alpha_scalper` (`docker compose -p alpha_scalper -f alpha_scalper/docker-compose.yml`).
- **Docker network:** `alpha_scalper_net` (isolated bridge; no accidental `--remove-orphans` against `/opt/pumpfun`).
- **PostgreSQL / TimescaleDB port:** bound strictly to `127.0.0.1:${POSTGRES_LOCAL_PORT:-15432}:5432` (never `0.0.0.0`).
- **Redis port:** zero host port binding; reachable only inside `alpha_scalper_net` with `REDIS_PASSWORD`.
- **Volumes:** isolated named volumes `alpha_timescaledb_data`, `alpha_redis_data`, `alpha_spool_data`, `alpha_exports_data`, `alpha_research_data`, `alpha_logs_data`.

---

## 5. Ready-to-Apply Dashboard & Nginx Integration Snippet (Not Applied in Stage 0 PR)

To preserve strict path isolation with the existing `/opt/pumpfun` deployment and `PUMPFUN_ALPHA_RESEARCH_V2_2` regression suite, root `deploy/nginx.conf` and `PUMPFUN_ALPHA_RESEARCH_V2_2/dashboard/radar.html` are **not modified** in this Stage 0 PR.

Once the owner approves exposing Stage 0 read-only research outputs at `https://pumpfun.agentlead.cloud/alpha_scalper/`, apply the following two snippets manually:

### A. Root `deploy/nginx.conf` Location Block

Insert inside the `server { ... }` block of `deploy/nginx.conf` (with an isolated read-only volume mount in root `docker-compose.yml`, e.g., `/opt/alpha_scalper_exports:/alpha_exports:ro`):

```nginx
    # ALPHA SCALPER V2.1 Stage 0 (read-only research summaries & static viewer; zero trading API)
    location = /alpha_scalper {
        return 301 /alpha_scalper/;
    }
    location /alpha_scalper/ {
        alias /srv/alpha_scalper/dashboard/;
        index index.html;
        autoindex off;
        add_header Cache-Control "no-store" always;
        add_header X-Content-Type-Options nosniff always;
    }
    location ~ ^/alpha_scalper/data/([a-z0-9_]+\.json)$ {
        alias /alpha_exports/$1;
        add_header Cache-Control "no-store" always;
        add_header X-Content-Type-Options nosniff always;
    }
```

### B. Dashboard `<nav>` Link (`PUMPFUN_ALPHA_RESEARCH_V2_2/dashboard/radar.html`)

Add inside `<nav>...</nav>` alongside the existing V2.2 links:

```html
  <a href="/alpha_scalper/">Alpha Scalper V2.1 (Stage 0)</a>
```
