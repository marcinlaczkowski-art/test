# ALPHA SCALPER V2.1 — Data Sources & Verification Registry

Stage 0 separates **verified empirical feeds** from **plan-gated / unverified feeds**. No feed is claimed operational on mainnet unless empirically verified, and every source is governed by explicit rate budgets so co-located `/opt/pumpfun` services are never starved or rate-limited.

---

## 1. Source Verification Matrix

| Source | Protocol / Endpoint | Stage 0 Status | Plan / Key Requirement | Configured Budget / Guard |
| --- | --- | --- | --- | --- |
| **Helius LaserStream / Yellowstone gRPC** | gRPC (`HELIUS_LASERSTREAM_ENDPOINT`) | `NOT_VERIFIED / BLOCKED` | Mainnet requires Helius Business (\$499/mo) or Professional (\$999/mo) plan | Adapter + `MOCK` mode ready; blocked on mainnet until owner confirms paid plan |
| **Helius WebSocket (`logsSubscribe`)** | WSS (`SOLANA_WS`) | `VERIFIED_EMPIRICAL` (per-mint / scoped); program firehose gated | Helius RPC/WS key (`SOLANA_WS`) | `HELIUS_WS_PROGRAM_SUBSCRIBE_ENABLED=false` default; `HELIUS_MAX_RPS_BUDGET=4.0`; `HELIUS_MAX_CREDITS_PER_HOUR=150000` |
| **PumpPortal WebSocket** | `wss://pumpportal.fun/api/data` | `VERIFIED_EMPIRICAL` (creation + migration); per-token trades `NOT_VERIFIED` without key | `subscribeNewToken` & `subscribeMigration` free; per-token trades require paid `PUMPPORTAL_API_KEY` | `PUMPPORTAL_SUB_NEW_TOKEN=true`, `PUMPPORTAL_SUB_MIGRATION=true`, `PUMPPORTAL_MAX_TOKENS=200` |
| **Solana RPC Backfill** | JSON-RPC (`SOLANA_RPC`) | `VERIFIED_EMPIRICAL` | `SOLANA_RPC` endpoint | `RPC_BACKFILL_MAX_RPS=2.0`, `RPC_MAX_SIGS_PER_GAP=500`, `RPC_MAX_SLOT_SPAN=1500` |
| **Shared `pfproxy`** | HTTP (`PF_PROXY_BASE_URL`, default `http://127.0.0.1:8095` or `http://pfproxy:8095`) | `VERIFIED_EMPIRICAL` (metadata/backfill helper) | Co-located `/opt/pumpfun` proxy | Hard cap `PF_PROXY_MAX_RPS_BUDGET=0.5` (`le=1.5`); direct `frontend-api-v3.pump.fun` strictly forbidden |
| **Daily Historical Exports** | `https://pumpfun.agentlead.cloud/live/export/index.json` (`2026-12-02.tar.gz`, `2026-12-03.tar.gz`, ...) | `VERIFIED_EMPIRICAL` (historical archive) | Public read-only archive | Strictly `ingest_mode=BACKFILL`, `availability_ts=None`, pre-Dec-5 fictional fills excluded |

---

## 2. Detailed Source Specifications

### 2.1 Helius LaserStream / Yellowstone gRPC (`NOT_VERIFIED / BLOCKED`)

- **Why `BLOCKED` on mainnet:** Helius LaserStream / Yellowstone gRPC streaming requires a **Helius Business (\$499/mo)** or **Professional (\$999/mo)** subscription. It cannot be verified on free/developer tiers.
- **Stage 0 implementation:** The gRPC adapter interface and `MOCK` replay stream are implemented and unit-tested so Stage 0+ can plug in `HELIUS_LASERSTREAM_ENDPOINT` and `HELIUS_LASERSTREAM_TOKEN` once the owner confirms an eligible plan.
- **Honesty invariant:** Stage 0 never claims LaserStream mainnet verification without a live credential probe.

### 2.2 Helius WebSocket (`logsSubscribe`)

- **Monitored programs:**
  - `PUMP_PROGRAM`: `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P`
  - `PUMPSWAP_PROGRAM`: `pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA`
- **Observed empirical throughput:** `PUMP_PROGRAM` alone emits roughly **33,754 tx/min** (~562.6 tx/sec) across Solana mainnet.
- **Credit & CPU protection:**
  - `HELIUS_WS_PROGRAM_SUBSCRIBE_ENABLED` defaults to `false` so a fresh deployment does not immediately consume ~150k+ credits/hour or saturate disk/CPU on the co-located VPS.
  - `HELIUS_MAX_CREDITS_PER_HOUR` defaults to `150_000` as a circuit breaker guard.
  - `HELIUS_MAX_RPS_BUDGET` defaults to `4.0` RPS for companion RPC calls.
- **`"Log truncated"` handling:** Solana RPC/WS nodes truncate program log arrays when log output exceeds runtime buffer limits. Whenever `"Log truncated"` appears in `logMessages`, the decoder **must not** pretend the transaction was fully parsed: it flags `DataQualityFlag.LOG_TRUNCATED` and schedules targeted RPC `getTransaction` backfill (subject to `SolanaRpcConfig` budgets) to recover full inner instructions and token balances.

### 2.3 PumpPortal WebSocket (`wss://pumpportal.fun/api/data`)

- **Verified free streams:**
  - `subscribeNewToken` — new Pump.fun token creations.
  - `subscribeMigration` — bonding-curve to PumpSwap graduation events (verified in legacy `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py`).
- **Paid / gated stream:**
  - `subscribeTokenTrade` requires a funded/paid `PUMPPORTAL_API_KEY`. Without `PUMPPORTAL_API_KEY`, per-token PumpPortal trades remain `NOT_VERIFIED` and disabled (`PUMPPORTAL_MAX_TOKENS=200` cap when enabled).
- **Timestamp note:** PumpPortal messages do not provide a canonical Solana block time; `ts_chain` remains `None` unless enriched from an on-chain block/tx source, and `ts_recv` records exact UTC receipt.

### 2.4 Solana RPC Backfill (`SOLANA_RPC`)

Used strictly for **gap recovery**, **log-truncation repair**, and **account/pool verification**:

- Calls `getSignaturesForAddress` and `getTransaction` (`jsonParsed` / `maxSupportedTransactionVersion: 0`).
- Bounded by `RPC_BACKFILL_MAX_RPS = 2.0`, `RPC_MAX_SIGS_PER_GAP = 500`, and `RPC_MAX_SLOT_SPAN = 1500` so recovery bursts never exhaust shared Helius RPC limits used by `/opt/pumpfun`.
- Any unrecovered or partially recovered slot window is persisted in `coverage_gaps` with `GAP_DETECTED`, `PARTIAL`, or `UNRECOVERABLE`.

### 2.5 Shared `pfproxy` (`PF_PROXY_BASE_URL`)

- **Rule:** Direct HTTP requests to `https://frontend-api-v3.pump.fun` from the VPS are **strictly forbidden**.
- **Reason (Trap 1A.4):** Pump.fun enforces strict **IP-wide HTTP 429** limits. Direct polling from `alpha_scalper` would rate-limit and disrupt all 16 co-located `/opt/pumpfun` containers (`livepart`, `realpump`, `v3sim2`, `curve98`, `recorder`, `pathrec`, etc.).
- **Enforcement:** `SolanaRpcConfig.allow_direct_pumpfun_frontend_api` is hard-locked to `False` via Pydantic field validator (`_forbid_direct_pumpfun_api`). All metadata/legacy-API lookups must route through `PF_PROXY_BASE_URL` under `PF_PROXY_MAX_RPS_BUDGET = 0.5` RPS (configurable up to `1.5` RPS max).

### 2.6 Daily Historical Exports (`BACKFILL` Only)

- **Source:** `https://pumpfun.agentlead.cloud/live/export/index.json` (generated by legacy `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/path_recorder.py`, including verified archives `2026-12-02.tar.gz` and `2026-12-03.tar.gz`).
- **Contents:** `paths/` (`decisions.jsonl`, `quotes.jsonl`), `migrations/`, `migrations_late/`, `ticks/`.
- **Timestamp & Quality Enforcement:**
  - Always ingested with `ingest_mode = IngestMode.BACKFILL`.
  - `availability_ts` **must remain `None`** (enforced by `TimestampEnvelope` and `SwapEventModel` validators).
  - Pre-Dec-5 fictional paper fills are filtered via `LegacyImportConfig.fictional_paper_cutoff_utc = "2026-12-05T00:00:00Z"`.
