# ALPHA SCALPER V2.1 — Stage 0

> **Stage 0 Status:** Strictly **read-only** market data foundation, lifecycle reconstruction, and zero-look-ahead quantitative research engine for Solana Pump.fun and PumpSwap.
>
> **Hard Safety Locks:** `TRADING_ENABLED = False` and `SIGNING_ENABLED = False` are enforced at module import (`__init__.py`), Pydantic validation (`config/settings.py`), container build (`Dockerfile`), and Compose runtime (`docker-compose.yml`). Zero wallet keypairs or transaction-signing libraries are included in Stage 0.

---

## Documentation Index

| Document | Purpose |
| --- | --- |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | Modular Stage 0 dataflow, safety locks, VPS resource isolation, and optional Nginx/dashboard integration snippet |
| [DATA_SOURCES.md](docs/DATA_SOURCES.md) | Verification status (`VERIFIED_EMPIRICAL` vs `NOT_VERIFIED / BLOCKED`), rate budgets, and backpressure rules for every feed |
| [DATABASE_SCHEMA.md](docs/DATABASE_SCHEMA.md) | PostgreSQL + TimescaleDB hypertables, `event_keys` plain-table deduplication design, retention, and disk sizing math |
| [TIMESTAMP_POLICY.md](docs/TIMESTAMP_POLICY.md) | Full 17-field `TimestampEnvelope`, UTC enforcement, `LIVE` vs `BACKFILL` separation, and zero-look-ahead invariants |
| [DATA_QUALITY.md](docs/DATA_QUALITY.md) | `DataQualityFlag` taxonomy, fail-closed guards, durable disk spool recovery, and gap recovery |
| [RESEARCH_METHODOLOGY.md](docs/RESEARCH_METHODOLOGY.md) | Full-observation rule (`observe_from_creation=True`), cohort bands, outcome labels, MFE/MAE vs executable return, and bootstrap testing |
| [LEGACY_SYSTEM.md](docs/LEGACY_SYSTEM.md) | Audit of `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/`, Bot V3 wallet memory lineage, and all 7 empirical data traps |

---

## Quickstart (Local Development & Testing)

1. **Install in editable mode with dev tooling (Python >= 3.11, tested on 3.12):**
   ```bash
   pip install -e "./alpha_scalper[dev]"
   ```
2. **Create a local environment file (never commit `.env`):**
   ```bash
   cp alpha_scalper/.env.example alpha_scalper/.env
   # Or copy alpha_scalper/config.local.example for local non-Docker overrides
   ```
3. **Run lint, type checks, and unit tests (MOCK mode, zero live network calls required):**
   ```bash
   ruff check alpha_scalper
   mypy alpha_scalper
   pytest alpha_scalper/tests -q
   ```

---

## Isolated Docker Compose Runbook

`alpha_scalper` runs as an **independent Compose project** (`alpha_scalper`) completely separated from `/opt/pumpfun`:

- Bound only to `127.0.0.1:15432` (PostgreSQL/TimescaleDB); Redis is internal-only on `alpha_scalper_net`.
- Enforces non-root UID `10001` (`alphascalper`), UTC timezone, and explicit memory/CPU caps (`768m` TimescaleDB, `128m` Redis, `384m` Collector).

```bash
# 1. Configure .env with strong random passwords for POSTGRES_PASSWORD and REDIS_PASSWORD
cp alpha_scalper/.env.example alpha_scalper/.env

# 2. Start TimescaleDB, Redis, and Collector in MOCK mode
docker compose -p alpha_scalper -f alpha_scalper/docker-compose.yml up -d --build

# 3. Initialize schema & verify connections
docker compose -p alpha_scalper -f alpha_scalper/docker-compose.yml exec -T collector python scripts/initialize_db.py
docker compose -p alpha_scalper -f alpha_scalper/docker-compose.yml exec -T collector python scripts/check_connections.py

# 4. Run real-PostgreSQL integration tests against localhost:15432
TEST_REAL_POSTGRES=1 pytest alpha_scalper/tests -q
```

---

## CLI Runbook (`main.py` & `scripts/`)

Inside `alpha_scalper/` (or inside the `collector` container):

| Command | Purpose |
| --- | --- |
| `python scripts/initialize_db.py` | Apply idempotent TimescaleDB/PostgreSQL schema migrations |
| `python scripts/check_connections.py` | Verify PostgreSQL, TimescaleDB extension, Redis, and safe config summary (lengths only) |
| `python scripts/check_connections.py --healthcheck-only` | Lightweight container healthcheck invoked by Docker |
| `python main.py collect` | Run Stage 0 ingestion & lifecycle collector (`COLLECTOR_MODE=MOCK` or `LIVE_COLLECT`) |
| `python main.py backfill` | Import historical daily export archives (`ingest_mode=BACKFILL`, `availability_ts=None`) |
| `python main.py research` | Execute zero-look-ahead cohort, feature, outcome, and execution-simulation pipeline |

---

## Secret & Public-Repo Hygiene

- **Never** commit `.env`, API keys, server IPs, or DSN passwords.
- `config/settings.py` enforces `SecretMaskingFilter` and `mask_sensitive_text()` across all loggers and `Settings.safe_summary()` reports **key lengths only** (`solana_rpc_len`, `solana_ws_len`, `laserstream_token_len`, `pumpportal_api_key_len`).
- GitHub Actions workflows (`.github/workflows/alpha_ci.yml`, `alpha_diag.yml`, `alpha_deploy.yml`) use manual `workflow_dispatch` for VPS access and scrub all SSH output before logging.
