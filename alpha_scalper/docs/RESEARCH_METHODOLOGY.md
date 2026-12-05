# ALPHA SCALPER V2.1 — Quantitative Research Methodology

Stage 0 exists to build **clean, causal, survivorship-free market datasets** and test hypotheses rigorously before any capital or execution logic is considered in future stages.

---

## 1. Full-Lifecycle Observation (`observe_from_creation = True`)

A critical design rule from Section 6.4 (enforced in `LifecycleConfig._enforce_full_observation`):

- **Tokens must be observed from creation (`observe_from_creation = True`).**
- `CURVE_ANALYTIC_20PCT = 20.0` (`reached_20pct_curve` on `tokens`) is an **analytic cohort threshold only — NEVER a collection filter**.
- **Why:** Filtering collection at `>= 20%` curve progress creates severe survivorship/selection bias, blinds early-bundle/creator forensics, and prevents reconstructing pre-threshold volume, wallet dispersal, and failure rates.

### Market State Transitions (`MarketState`)

`market_lifecycle_events` records every state transition:

```text
UNKNOWN ──▶ BONDING_CURVE ──▶ GRADUATED ──▶ INACTIVE
                  │                            ▲
                  └────────────────────────────┘ (inactivity_timeout_s=7200 / max_observation_horizon_s=86400)
```

---

## 2. Cohort Definitions & Time Windows (`ResearchConfig` & `LifecycleConfig`)

Stage 0 strictly partitions markets by `market_type` and `market_id` (`PUMP_BONDING_CURVE` vs `PUMPSWAP_AMM` vs external pools):

| Cohort / Band | Definition | Config Parameters |
| --- | --- | --- |
| **Full Creation Universe** | All newly created Pump.fun mints observed from creation | `observe_from_creation = True` |
| **20%+ Analytic Cohort** | Subset crossing `bonding_curve_progress_pct >= 20%` | `analytic_curve_20pct_threshold = 20.0` |
| **Primary Curve Band** | Active bonding-curve accumulation window | `primary_band_min_pct = 25.0`, `primary_band_max_pct = 85.0` |
| **Late Curve Band** | Pre-migration / high-progress bonding-curve window | `late_band_min_pct = 85.0`, `late_band_max_pct = 100.0` |
| **Post-Migration PumpSwap** | Graduated `PUMPSWAP_AMM` pools (`is_verified_pool = True`, `quote_mint = WSOL`) | Separated by `market_id` |

### Standardized Time Grids

- **Pre-event lookback windows:** `(30, 15, 10, 5, 1)` minutes (`pre_event_windows_min`).
- **OHLCV / reserve bar intervals:** `(15, 60, 300)` seconds (`bar_intervals_sec`).
- **Forward outcome horizons:** `(1, 5, 15, 30, 60)` minutes (`outcome_horizons_min`).

---

## 3. Outcome Taxonomy (`ResearchConfig`)

For each causal evaluation point `T` (where features use **only** data with `availability_ts <= T`), forward outcomes over horizons `{1, 5, 15, 30, 60}` min classify price & liquidity trajectories without look-ahead:

| Outcome Label | Default Threshold (`settings.py`) | Meaning |
| --- | --- | --- |
| `PUMP_50` | `pump_50_pct = +0.50` (+50%) | MFE reaches `+50%` within horizon |
| `PUMP_100` | `pump_100_pct = +1.00` (+100%) | MFE reaches `+100%` (2x) within horizon |
| `PUMP_300` | `pump_300_pct = +3.00` (+300%) | MFE reaches `+300%` (4x) within horizon |
| `DUMP` | `dump_pct = -0.35` (-35%) | MAE or horizon return drops `<= -35%` |
| `STAGNATION` | `stagnation_band_pct = 0.10` (±10%) | Price remains bounded inside `[-10%, +10%]` |
| `FAILED_BREAKOUT` | `failed_breakout_min_mfe_pct = +0.25`, `failed_breakout_end_max_pct = -0.05` | Peaks `>= +25%` then closes `<= -5%` at horizon end |
| `LIQUIDITY_LOSS` | `liquidity_loss_pct = -0.70` (-70%) | Pool SOL / reserve depth collapses by `>= 70%` (rug / outflow trap) |

---

## 4. MFE / MAE vs Executable Return

A central lesson from `PUMPFUN_ALPHA_RESEARCH_V2_2` (where paper bots showed positive mark-to-market MFE while losing money in realistic simulations) is that **spot price MFE/MAE is not executable PnL**. Stage 0 reports both separately:

1. **Mark-to-Market MFE / MAE:**
   - Computed from reserve-derived or verified-swap mid/spot prices over `[T, T + H]`.
   - Measures theoretical upside excursion (MFE) and adverse drawdown (MAE).
2. **Simulated Executable Return (`ResearchConfig`):**
   - **Execution delay:** `execution_delay_seconds = 3.0` (entry price is evaluated at `T + 3.0s` — never at signal time `T`).
   - **Stake size & AMM price impact:** `sim_trade_size_sol = 0.10` SOL routed through exact constant-product reserve impact (`virtual_sol_reserves`, `virtual_token_reserves` on Pump.fun bonding curve or pool vault balances on PumpSwap) plus pool/protocol fees.
   - **Fixed Solana network + priority/tip fees:** `network_plus_tip_fee_sol = 0.00011` SOL per transaction leg (entry + exit).
   - **Liquidity-loss / dead-pool guard:** If pool reserves collapse (`LIQUIDITY_LOSS`) or `quote_mint != WSOL`, exit valuation reflects actual executable slippage rather than stale last-trade prices.

---

## 5. Statistical Rigor & Out-of-Time Discipline

- **Bootstrap Confidence Intervals:** `bootstrap_iterations = 500`, deterministic `random_seed = 42` for reproducible CIs on mean/median executable return and hit rates.
- **Chronological Out-of-Time (OOT) Splits:** Never randomly shuffle time-series trades across train/test splits.
- **No `BACKFILL` Latency Claims:** `BACKFILL` datasets (`2026-12-02.tar.gz`, `2026-12-03.tar.gz`) may validate structural hypotheses, trap detectors, and reserve math, but **only `LIVE` rows with verified `availability_ts`** may substantiate real-time signal latency or live OOT performance.
- **Current Empirical Baseline:** Legacy `PUMPFUN_ALPHA_RESEARCH_V2_2/V2_2_KNOWN_LIMITATIONS.md` explicitly records `EDGE_STATUS = NOT_ESTABLISHED` (`STATUS_C_ECONOMICALLY_VALIDATED = False`). Stage 0 makes **zero** claim of profitable edge until proven on clean Stage 0 datasets.
