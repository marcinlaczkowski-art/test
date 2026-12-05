# ALPHA SCALPER V2.1 — Legacy System Audit & Empirical Data Traps

This document records the empirical audit of `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/` and documents all **7 empirical data traps** (Section 1A.7) plus the **Bot V3 wallet memory** lineage (Section 11.8) that shaped Stage 0's architecture.

---

## 1. Audited Files in `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/`

| Legacy File | Key Audited Functions / Classes | Verification Status | Findings & Stage 0 Relevance |
| --- | --- | --- | --- |
| `tools/chain_feed.py` | `decode_event`, `to_trade`, `Feed`, `handler`, `main` (`EV_PUMP`, `EV_BUY`, `EV_SELL`) | `VERIFIED_EMPIRICAL` | Decodes Pump.fun `TradeEvent` (`bddb7fd34ee661ee`) & PumpSwap `BuyEvent`/`SellEvent` (`67f4521f2cf57777` / `3e2f370aa503dc2a`) from Helius WS `logsSubscribe` + PumpPortal `subscribeMigration`; documented 98/100 match vs pump.fun API; includes non-WSOL `quote` conversion in `to_trade`. |
| `tools/price_stream.py` | `b58decode`, `b58encode`, `on_curve`, `find_pda`, `bonding_curve_address`, `decode_curve`, `curve_price_sol`, `decode_pool`, `decode_damm`, `damm_price_sol`, `token_amount`, `watchlist`, `WS`, `PriceStream` | `VERIFIED_EMPIRICAL` | Verified `CURVE_SIZE = 206`, bonding-curve PDA derivation (`["bonding-curve", mint]`), PumpSwap vault decoding, and Meteora DAMM v2 `Q64.64` `sqrt_price` offset `@456` against Jupiter quotes. |
| `tools/curve_bot.py` | `max_hold`, `decode_curve_full`, `progress_strats`, `curve_buy`, `curve_sell`, `CurveBot`, `VOID_MINTS`, `VOID_POS` | `NOT_VERIFIED` (strategy edge) / `VERIFIED_EMPIRICAL` (curve math & traps) | Constant-product bonding-curve math (`INIT_REAL_TOKENS = 793_100_000 * 10**6`, `MAX_REAL_SOL = 100`) and empirical trap guards (`VOID_MINTS`, `VOID_POS`, `QUOTE_CHECK`). Underlying strategy sample was small (`22` coins, CI `-6%..+31%`, statistically insignificant). |
| `tools/forensics_monitor.py` | `keys_of`, `logs_of`, `token_deltas`, `parse_create`, `analyze_early`, `first_funder`, `score_launch`, `is_revival`, `parse_ts`, `subject_token`, `token_age_h`, `Forensics` | `VERIFIED_EMPIRICAL` (detectors) / `NOT_VERIFIED` (predictive edge) | Detects create-slot bundles (`MINT_AUTHORITY = TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM`), multi-recipient token dispersal (`DISPERSAL_SLOTS = 5`), common funders/hubs, and dead-token revivals via GeckoTerminal. |
| `tools/recorder.py` | `day`, `slim`, `Recorder`, `parser`, `main` | `VERIFIED_EMPIRICAL` | Records delayed (1h / 2.5h post-event) migration & launch trade tapes (`migrations/`, `migrations_late/`, `launches/`, `launch_tapes/`). Strictly post-hoc `BACKFILL` data. |
| `tools/pf_proxy.py` | `cache_key`, `Proxy`, `handler`, `main` | `VERIFIED_EMPIRICAL` | Shared rate-limited cache proxy (`http://pfproxy:8095`) in front of `https://frontend-api-v3.pump.fun` with 429 cooldown & `chainfeed` fallback (`>= 90%` match gate). |
| `tools/path_recorder.py` | `day`, `PathRecorder`, `parser`, `main` | `VERIFIED_EMPIRICAL` | Packages daily `paths/` (`decisions.jsonl`, `quotes.jsonl`), `migrations/`, `migrations_late/`, and `ticks/` into `/live/export/YYYY-MM-DD.tar.gz`. |
| `tools/v3_bot.py` | `top_dumpers`, `parse_trades`, `features`, `dump_signal`, `find_dip`, `new_buyer_rate`, `buy_sell_ratio`, `kelly_stake`, `top_wallet_share`, `Memory`, `V3Bot` | `NOT_VERIFIED` (live profitability; `v3sim`/`v3sim50` disabled Dec 5 due to losses/API load) | Post-migration fast-entry simulation (`A: 2-8s`, `B: 30-45s`, `C` window), dump-watch exits, and `Memory` wallet blacklist/whitelist. |
| `tools/swing.py` | `zigzag`, `swing_map`, `dip_entry`, `osc_signal` | `NOT_VERIFIED` (live edge) | Pure candle zigzag pivot & swing-drop detector (`th = 0.07`, `min 30 bars`) used by `maturedip` / `matureosc`. |
| `tools/trend.py` | `ema`, `slope`, `candles_to_bars`, `trend_features`, `activity`, `dip_rebound`, `is_rising` | `VERIFIED_EMPIRICAL` (null finding) | Tested on `29.11–1.12` dataset (~16.5k 15m samples): trend label alone did **not** predict 2h outcomes (`+10%` after costs: rising 23%, sideways 26%, falling 22%). |
| `tools/migration_shapes.py` | `load`, `price`, `analyze`, `fisher_greater`, `report`, `fetch`, `main` | `VERIFIED_EMPIRICAL` (offline harness) | Pre-registered hypothesis test for slow-migration vs fast-migration post-graduation trajectories on daily `.tar.gz` packs. |
| `tools/exit_timing.py` | `load_mints`, `get`, `analyze`, `report`, `main` | `NOT_VERIFIED` (historical API candle bias) | Evaluates fixed-horizon exits (`1..60 min`) and `DEAD_LEVEL = 0.20` using Pump.fun 1m candles (`COST = 0.03`). |

> **Overall Legacy Research Status (`PUMPFUN_ALPHA_RESEARCH_V2_2/V2_2_KNOWN_LIMITATIONS.md`):**
> `EDGE_STATUS = NOT_ESTABLISHED` (`STATUS_C_ECONOMICALLY_VALIDATED = False`).

---

## 2. Bot V3 Wallet Memory (`v3_bot.py` `Memory` Class — Section 11.8)

`PUMPFUN_ALPHA_RESEARCH_V2_2/tools/v3_bot.py` (`Memory`, lines 254–317) maintains a JSON wallet reputation store (`wallet_memory.json` / `v3sim2_wallet_memory.json`) populated from historical dumps and live simulation outcomes:

- **`bad_creators` (TTL: 90 days):** Creator addresses whose tokens dumped or lost `<= -50%` (`result <= -0.5` or `dumped=True`). Any token by a listed creator is blocked.
- **`bad` (TTL: 30 days):** First 5 early buyers (`early[:5]`) and top `dumpers` from prior rug/dump events. Blocks entry if `>= 2` wallets in `first20` appear in `bad`.
- **`bad_names` (TTL: 24 hours):** Normalized ticker symbols (`norm_name(symbol)`) of tokens dumped in the last 24h (copycat-rug protection).
- **`good`:** Wallets in `first20` of tokens that achieved `>= +50%` (`result >= 0.5`), counted via `good_count(first20)`.

**Stage 0 Status:** Documented here as historical research lineage and potential future feature/entity-memory schema. **Not activated as a live trading or filtering signal in Stage 0** (`TRADING_ENABLED=False`). Note that legacy `v3sim2` deliberately runs `--no-blacklist` on the VPS specifically to measure whether the blacklist helps or hurts.

---

## 3. The 7 Empirical Data Traps (Section 1A.7)

Stage 0's models, decoders, and database constraints directly prevent seven traps verified in live VPS operations and historical `.tar.gz` archives (`2026-12-02.tar.gz`, `2026-12-03.tar.gz`):

### Trap 1: Non-WSOL `quote_mint` Mispricing
- **Wild evidence (`2026-12-02.tar.gz` & `alpha_scalper/tests/fixtures/real_migration_samples.json`):** Mint `2Ga2rhtVxYicPttXmGnBDptb3Fixb75JYzAzTFp7pump` (`PUMP`) traded on `pump_amm` with **`quote_mint = 121rS26KGXLNNTL2KezjhhnCvujsi3wCaRN9dNJ5pump`** instead of WSOL (`So11111111111111111111111111111111111111112`).
- **Failure mode:** Assuming every `pump_amm` quote vault is SOL lamports turns non-SOL token units into fake SOL volume/liquidity.
- **Stage 0 guard:** `SwapEventModel` and `MarketInstanceModel` store explicit `quote_mint` and `quote_decimals`, flagging non-WSOL markets with `DataQualityFlag.NON_WSOL_QUOTE`.

### Trap 2: API Relayer vs On-Chain Signer Identity (`trader_api` vs `trader`)
- **Wild evidence:** Relayer / router wallet **`HTVZVEQMBsNanubDPTs3CxDAEGNFQHJY8c1441iy2S5r`** appeared across many Pump.fun API trades as `trader` when the actual on-chain user/fee-payer differed (or vice versa across API vs raw log decoding).
- **Failure mode:** Wallet-intelligence and `first20` concentration counts misclassify a shared relayer wallet as a single whale or repeat dumper.
- **Stage 0 guard:** `SwapEventModel` stores **both** `trader` (on-chain signer/user) and `trader_api` (API-reported trader/relayer) separately.

### Trap 3: Multi-Pool `Rings` / Foreign-Pool Pollution
- **Wild evidence:** Tokens like `Rings` had parallel external pools alongside the primary tracked pool. Swaps from an unverified or secondary pool interleaved into a single mint price feed caused artificial price spikes/crashes.
- **Failure mode:** Merging trades by `mint` alone produces phantom volatility and false breakout/stop-loss triggers.
- **Stage 0 guard:** `market_instances` assigns distinct `market_id` per `(mint, market_type, pool_address)` with `is_verified_pool`, and foreign pools are tagged `DataQualityFlag.FOREIGN_POOL_IGNORED` or `UNVERIFIED_POOL`.

### Trap 4: Meteora Single-Transaction & Liquidity-Outflow Rugs
- **Wild evidence:** Legacy `docker-compose.yml` documents that `realpaper` lost `-$5.5k` across `1,357` positions by Dec 4 due to liquidity-outflow rugs on Meteora; `V2_2_KNOWN_LIMITATIONS.md` records `41 / 650` external AMM migrations as `RESERVE_RECONSTRUCTION_INCOMPLETE` because swap tapes lacked LP add/remove instructions, and last-trade prices hid emptied pools.
- **Failure mode:** Spot price stays high after the last swap while LP withdrawal drains pool SOL to near zero.
- **Stage 0 guard:** `reserve_snapshots` tracks pool reserves explicitly (`reconstruction_status`), `MarketType` separates `METEORA_DAMM_V2` / `METEORA_DBC` from `PUMPSWAP_AMM`, and `ResearchConfig` models `LIQUIDITY_LOSS` (`-70%` reserve drop).

### Trap 5: Pre-Dec-5 Fictional Fills & Stale-Curve Pricing (`VOID_MINTS` / `VOID_POS`)
- **Wild evidence (`curve_bot.py` & `docker-compose.yml`):**
  - `$PUMP` (`pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn`) traded on PumpSwap while its bonding-curve account still read `62 SOL` (29x below market price), creating a fictional **`+2830%`** paper return (`VOID_MINTS`).
  - `K45M` on `6mC42H42ibkiQr6XKn6DzSR9fjyVZod2XmiAT4Hmpump` received a Jupiter quote of `25 SOL` for tokens worth `~0.05 SOL` on PumpSwap (`VOID_POS`).
  - Legacy paper bots (`holdbot`, `gradbot`, `popbot`, etc.) were shut down on Dec 2 / Dec 4–5 after fictional/stale fills invalidated results.
- **Stage 0 guard:** `LegacyImportConfig.exclude_pre_dec5_fictional_fills = True` with `fictional_paper_cutoff_utc = "2026-12-05T00:00:00Z"`, plus strict `MarketState` (`BONDING_CURVE` vs `GRADUATED`) checks preventing stale bonding-curve reads after migration.

### Trap 6: Non-Standard Bonding Curves
- **Wild evidence (`curve_bot.py` line 68):** Standard Pump.fun bonding curves migrate around ~85 SOL (`MAX_REAL_SOL = 100`). Curves exceeding 100 SOL follow non-standard parameters.
- **Stage 0 guard:** Classified as `MarketType.PUMP_NON_STANDARD_CURVE`, `tokens.is_non_standard_curve = True`, and `DataQualityFlag.NON_STANDARD_CURVE`.

### Trap 7: Clamped Timestamps, Backfill Leakage & Shared-IP 429 Bans
- **Wild evidence (`V2_2_DATA_INTEGRITY_REPORT.md` & `pf_proxy.py`):** Legacy V2.1 clamped `min(acquired_at_ms, signal_ts_ms)` (look-ahead bias), treated delayed API polls as real-time signals, and triggered IP-wide `429` bans when multiple containers hit `frontend-api-v3.pump.fun` directly.
- **Stage 0 guard:** Strict 17-field `TimestampEnvelope` (no clamping, `BACKFILL` has `availability_ts = None`) and `SolanaRpcConfig._forbid_direct_pumpfun_api` enforcing `pfproxy` at `<= 0.5` RPS.
