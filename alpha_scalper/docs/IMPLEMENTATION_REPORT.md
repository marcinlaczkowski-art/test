# ALPHA SCALPER V2.1 — ETAP 0: MARKET DATA FOUNDATION
## Raport Implementacyjny i Weryfikacyjny (`IMPLEMENTATION_REPORT.md`)

Data wygenerowania (UTC): `2026-12-05`  
Katalog projektu: `alpha_scalper/`  
Tryb bezpieczeństwa Etapu 0: **`TRADING_ENABLED = False`**, **`SIGNING_ENABLED = False`** (twarda blokada walidatora Pydantic — brak kodu `BUY`/`SELL`, brak `execution/`, brak `risk/`, brak obsługi kluczy prywatnych).

---

## 1. Co zostało zaimplementowane (Macierz statusów inżynieryjnych)

Każdy komponent oznaczono wyłącznie jednym ze statusów: `DONE`, `PARTIAL`, `NOT_IMPLEMENTED`, `BLOCKED`, `NOT_VERIFIED`.

| Obszar / Komponent | Status | Dowód / Uzasadnienie |
|---|---|---|
| Izolowany szkielet `alpha_scalper/` + `pyproject.toml` | **DONE** | Zbudowany i przetestowany (`ruff` 0 błędów, `mypy` 0 błędów). |
| Konfiguracja `config/settings.py` (12 grup + blokady Etapu 0 + maskowanie sekretów) | **DONE** | Przetestowane w `test_settings_and_security.py` (`ValidationError` przy próbie włączenia handlu/podpisywania). |
| Schemat PostgreSQL + TimescaleDB (`001`–`004` SQL) + `PostgresDatabase` / `InMemoryDatabase` + `RedisCache` | **DONE** | 5 hypertabel (`raw_events`, `chain_events`, `market_lifecycle_events`, `swap_events`, `reserve_snapshots`), zwykła tabela `event_keys`, 5 repozytoriów, polityki kompresji i retencji. |
| Konfiguracja `Dockerfile` + `alpha_scalper/docker-compose.yml` | **DONE** | Przypięte wersje (`python:3.12.8-slim-bookworm`, `timescale/timescaledb:2.17.2-pg16`, `redis:7.4.1-alpine`), port Postgres `127.0.0.1`, Redis wyłącznie w sieci wewnętrznej z hasłem, UTC, healthchecki, limity CPU/RAM. |
| Uruchomienie stosu Docker na żywym serwerze VPS (`/opt/alpha_scalper`) | **BLOCKED** | Wymaga zatwierdzenia PR i ręcznego uruchomienia `.github/workflows/alpha_diag.yml` (`host_resources`) oraz `alpha_deploy.yml` przez właściciela; skrypt wdrożeniowy posiada bramkę bezpieczeństwa `>= 1536 MiB` wolnego RAM i `>= 15 GiB` wolnego dysku. |
| Uruchomienie stosu Docker + TimescaleDB + Redis w GitHub Actions CI (`alpha_ci.yml`) | **DONE** | Job `docker-and-timescaledb-integration` uruchamia kontenery Docker Compose, migracje SQL i testy z `TEST_REAL_POSTGRES=1` automatycznie przy PR. |
| Trwały bufor dyskowy `DurableEventBuffer` + `CheckpointManager` + `RecoveryManager` | **DONE** | Segmentowany append-only JSONL z sumą SHA-256, potwierdzeniami `spool.ack.jsonl` wyłącznie po zapisie w DB, ochroną wolnego dysku (`SpoolCapacityExceededError`) i detekcją uszkodzeń (`CORRUPT_SPOOL_RECORD`). |
| Deduplikacja `EventDeduplicator` (`RawEventModel` vs kanoniczny `event_keys`) | **DONE** | Klucz 4-elementowy `(signature, instruction_index, inner_instruction_index, event_index)` + jawne poziomy `dedup_confidence` dla kluczy zastępczych oraz łączenie `trader` (łańcuch) i `trader_api` (pośrednik API). |
| Dekodery binarne Pump.fun i PumpSwap + eliminacja 7 pułapek z 1A.7 | **DONE** | `100.0%` zgodności na 25 rzeczywistych transakcjach `pump_amm` (w tym WSOL i nie-WSOL) z archiwum `2026-12-02`; ochrona przed obcą pulą (`FOREIGN_POOL_IGNORED`), nie-WSOL `quote_mint`, `UNKNOWN_INSTRUCTION` i `"Log truncated"`. |
| Dekoder programu Meteora DAMM v2 (`cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG`) | **NOT_VERIFIED** | Zgodnie z Sekcją 7 rynki Meteora są rejestrowane jako osobny `MarketType.METEORA_DAMM_V2` bez zgadywania układu bajtów instrukcji. |
| Historyczna weryfikacja stałej opłaty `1.25%` na krzywej Pump.fun | **NOT_VERIFIED** | Wpisana w `program_registry.py` jako `VerificationStatus.NOT_VERIFIED` (`allow_historical_hardcode=False`) — silnik badawczy nie narzuca jej bez jawnej konfiguracji. |
| Adapter `HeliusLaserStreamAdapter` (Geyser gRPC Mainnet) | **BLOCKED** | Dokumentacja Helius potwierdza wymóg planu **Business (\$499/mies.)** lub **Professional (\$999/mies.)** dla LaserStream Mainnet. Zaimplementowano pełny interfejs oraz deterministyczny tryb `MOCK` (`MOCK_SYNTHETIC`). |
| Adapter `HeliusWebSocketAdapter` (`logsSubscribe` na poziomie programów) | **PARTIAL** | Kod klienta WebSocket (jedno połączenie na programy Pump.fun i PumpSwap, detekcja `"Log truncated"`, strażnik kredytów liczony od ilości danych (2 kredyty / 0,1 MB, `HELIUS_MAX_CREDITS_PER_HOUR`) z twardym dziennym budżetem `HELIUS_MAX_CREDITS_PER_DAY` zapisywanym na dysku — po przekroczeniu strumień jest zamykany, a kolejne połączenia tego dnia odrzucane) jest gotowy i przetestowany na transporcie wstrzykiwanym; ciągły pobór `LIVE_COLLECT` (~33 754 tx/min) wymaga weryfikacji budżetu kredytów konta Helius na VPS (`NOT_VERIFIED` w ruchu ciągłym 72h). |
| Adapter `PumpPortalAdapter` (`subscribeNewToken` + `subscribeMigration`) | **PARTIAL** | Kanały darmowe (`subscribeNewToken`, `subscribeMigration`) zaimplementowane zgodnie z `chain_feed.py`; strumień transakcji tokenów oznaczony `NOT_VERIFIED` przy braku płatnego `PUMPPORTAL_API_KEY`. |
| Import archiwów historycznych `LegacyImporter` (`BACKFILL`) | **DONE** | Bezpieczny odczyt `.tar.gz` (`filter="data"`), `ingest_mode=BACKFILL`, `availability_ts=None`, wykluczenie fikcyjnych pozycji sprzed `2026-12-05T00:00:00Z`. Przetworzono pełny eksport `2026-12-03.tar.gz` (`295 424` swapy, `1 208 742` ticki, `56 619` wycen Jupitera). |
| Silnik badawczy `research/` (Polars + DuckDB, brak look-ahead, MFE/MAE vs Executable Return) | **DONE** | Zbudowany i uruchomiony na danych syntetycznych oraz na pełnym zbiorze `BACKFILL` z dnia `2026-12-03` (wszystkie 6 plików wynikowych wygenerowane). |
| Moduły handlowe (`execution/`, `risk/`, `BUY`, `SELL`, podpisywanie kluczem, Smart Money, ML) | **NOT_IMPLEMENTED** | Celowo niewdrożone zgodnie z bezwzględnym zakazem Etapu 0 (Sekcje 2, 3.4, 5, 13.7, 14). |

---

## 2. Pełna struktura projektu

```text
alpha_scalper/
├── __init__.py
├── main.py
├── pyproject.toml
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── config.local.example
├── .gitignore
├── README.md
├── config/
│   ├── __init__.py
│   └── settings.py
├── storage/
│   ├── __init__.py
│   ├── postgres.py
│   ├── redis_cache.py
│   ├── migrations/
│   │   ├── 001_initial_schema.sql
│   │   ├── 002_timescale_hypertables.sql
│   │   ├── 003_indexes.sql
│   │   └── 004_research_schema.sql
│   └── repositories/
│       ├── __init__.py
│       ├── _helpers.py
│       ├── raw_events.py
│       ├── tokens.py
│       ├── swaps.py
│       ├── reserves.py
│       └── coverage.py
├── data/
│   ├── __init__.py
│   ├── models.py
│   ├── program_registry.py
│   ├── idl_registry.py
│   ├── instruction_decoder.py
│   ├── transaction_decoder.py
│   ├── swap_normalizer.py
│   ├── reserve_reconstructor.py
│   ├── lifecycle_manager.py
│   ├── durable_event_buffer.py
│   ├── checkpoint_manager.py
│   ├── event_deduplicator.py
│   ├── helius_laserstream_adapter.py
│   ├── helius_websocket_adapter.py
│   ├── pumpportal_adapter.py
│   ├── rpc_backfill.py
│   ├── legacy_import.py
│   └── stream_recorder.py
├── infrastructure/
│   ├── __init__.py
│   ├── retry_manager.py
│   ├── circuit_breaker.py
│   ├── connection_manager.py
│   ├── health_monitor.py
│   ├── data_quality_monitor.py
│   └── recovery_manager.py
├── research/
│   ├── __init__.py
│   ├── outcome_labels.py
│   ├── cohort_builder.py
│   ├── pattern_discovery.py
│   ├── market_coverage_report.py
│   └── export_dataset.py
├── scripts/
│   ├── __init__.py
│   ├── initialize_db.py
│   ├── check_connections.py
│   ├── start_collector.py
│   ├── stop_collector.py
│   ├── run_research.py
│   └── export_research.py
├── dashboard/
│   └── index.html
├── docs/
│   ├── ARCHITECTURE.md
│   ├── DATA_SOURCES.md
│   ├── DATABASE_SCHEMA.md
│   ├── TIMESTAMP_POLICY.md
│   ├── DATA_QUALITY.md
│   ├── RESEARCH_METHODOLOGY.md
│   ├── LEGACY_SYSTEM.md
│   └── IMPLEMENTATION_REPORT.md
└── tests/
    ├── __init__.py
    ├── conftest.py
    ├── test_data_integrity.py
    ├── fixtures/
    │   ├── onchain_payloads.py
    │   └── real_migration_samples.json
    ├── unit/
    │   ├── __init__.py
    │   ├── test_decoders_and_traps.py
    │   ├── test_lifecycle_and_reserves.py
    │   ├── test_research_pipeline.py
    │   └── test_settings_and_security.py
    └── integration/
        ├── __init__.py
        ├── test_collector_dedup_and_recovery.py
        └── test_docker_and_migrations.py
```

Dodatkowe izolowane pliki workflow GitHub Actions:
- `.github/workflows/alpha_ci.yml`
- `.github/workflows/alpha_diag.yml`
- `.github/workflows/alpha_deploy.yml`

Katalogi `alpha_scalper/data_store/` (`spool/`, `exports/`, `research/`) oraz `alpha_scalper/logs/` są tworzone automatycznie w czasie uruchomienia i wykluczone przez `.gitignore`.

---

## 3. Zastosowane wersje bibliotek i obrazów

Wszystkie zależności w `alpha_scalper/pyproject.toml` oraz obrazy w `Dockerfile` / `docker-compose.yml` są przypięte do konkretnych wersji (zero tagów `:latest`):

- Obraz bazowy Pythona: `python:3.12.8-slim-bookworm` (użytkownik nieuprzywilejowany UID `10001`, strefa `UTC`)
- Obraz bazy danych: `timescale/timescaledb:2.17.2-pg16`
- Obraz cache: `redis:7.4.1-alpine`
- Biblioteki runtime: `aiohttp==3.11.11`, `websockets==14.1`, `grpcio==1.68.1`, `pydantic==2.10.4`, `pydantic-settings==2.7.1`, `asyncpg==0.30.0`, `redis==5.2.1`, `polars==1.18.0`, `duckdb==1.1.3`, `numpy==2.2.1`
- Narzędzia deweloperskie i QA: `pytest==8.3.4`, `pytest-asyncio==0.25.0`, `ruff==0.8.4`, `mypy==1.14.0`

---

## 4. Konfiguracja Docker

Plik `alpha_scalper/docker-compose.yml` definiuje niezależny projekt `name: alpha_scalper` z własną siecią `alpha_scalper_net` i nazwanymi wolumenami (`alpha_timescaledb_data`, `alpha_redis_data`, `alpha_spool_data`, `alpha_exports_data`, `alpha_research_data`, `alpha_logs_data`):
- **`timescaledb`**: bindowanie wyłącznie na interfejs pętli zwrotnej `127.0.0.1:${POSTGRES_LOCAL_PORT:-15432}:5432`, wymuszenie `timezone=UTC`, `mem_limit: 768m`, `cpus: 0.8`, automatyczne wykonanie migracji z `./storage/migrations`, `pg_isready` healthcheck.
- **`redis`**: brak sekcji `ports` (całkowicie niedostępny spoza `alpha_scalper_net`), uwierzytelnianie `--requirepass`, `maxmemory 96mb`, `mem_limit: 128m`, `cpus: 0.2`, healthcheck `redis-cli ping`.
- **`collector`**: startuje dopiero po uzyskaniu statusu `healthy` przez `timescaledb` i `redis`, twardo ustawia `TRADING_ENABLED="false"` i `SIGNING_ENABLED="false"`, `mem_limit: 384m`, `cpus: 0.5`, rotacja logów JSON (`10m` x `3`).

Łączny limit stosu wynosi `1280 MiB` RAM i `1.5` vCPU.

---

## 5. Schemat bazy danych

Szczegółowy opis znajduje się w `docs/DATABASE_SCHEMA.md`. Zaimplementowano 4 powtarzalne migracje SQL (`001`–`004`):
- **Zwykłe tabele PostgreSQL:** `event_keys` (globalny klucz główny `event_key` umożliwiający natychmiastową deduplikację `O(1)` niezależnie od chunków czasowych TimescaleDB), `tokens`, `market_instances`, `collector_sessions`, `coverage_gaps`, `data_quality_events`, `program_versions`, `schema_migrations`, `research_runs`, `research_cohort_summary`.
- **Hypertabele TimescaleDB (partycjonowane po `ts_recv`):**
  - `raw_events` (chunk `6h`, kompresja po `1 dniu`, retencja surowych payloadów JSONB `14 dni` ze względu na wolumen ~33,7 tys. tx/min),
  - `chain_events` (chunk `1d`, kompresja po `7 dniach`),
  - `market_lifecycle_events` (chunk `1d`),
  - `swap_events` (chunk `6h`, dokładne liczby całkowite `NUMERIC(39,0)` dla `quote_amount_raw` i `token_amount_raw`, osobne kolumny `trader` i `trader_api`, kompresja po `7 dniach`),
  - `reserve_snapshots` (chunk `6h`, kompresja po `7 dniach`).
- **Tabele zarezerwowane pod Etap 1+ (Sekcja 11.8):** `wallets`, `wallet_relationships`, `features`, `signals`, `trades` (nieużywane na Etapie 0).
- **Indeksy (`003_indexes.sql`):** pełne pokrycie wszystkich 9 wzorców z Sekcji 11.9 zgodnych z partycjonowaniem TimescaleDB.

---

## 6. Źródła danych i ich ograniczenia

Szczegółowa specyfikacja w `docs/DATA_SOURCES.md`:
1. **Helius LaserStream / Geyser gRPC (`helius_laserstream_adapter.py`):** Mainnet wymaga planu Helius Business (\$499/mies.) lub Professional (\$999/mies.) — status **`BLOCKED` / `NOT_VERIFIED`** na obecnym koncie do czasu decyzji właściciela. Działa tryb `MOCK` (`IngestMode.MOCK`, `DataQualityFlag.MOCK_SYNTHETIC`).
2. **Helius WebSocket (`helius_websocket_adapter.py`):** Pojedyncze połączenie `logsSubscribe` z filtrem `{"mentions": [program_id]}` dla `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P` (Pump.fun) i `pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA` (PumpSwap). Pomiar z 4.12 wykazuje ok. `33 754 tx/min` na Pump.fun — przy obcinaniu logów węzła Solana adapter automatycznie wykrywa `"Log truncated"` i emituje `DataQualityFlag.LOG_TRUNCATED` oraz incydent jakości danych. Włączanie pełnego strumienia programowego jest chronione flagą `HELIUS_WS_PROGRAM_SUBSCRIBE_ENABLED` i strażnikiem `HELIUS_MAX_CREDITS_PER_HOUR`.
3. **PumpPortal WebSocket (`pumpportal_adapter.py`):** Jedno połączenie `wss://pumpportal.fun/api/data` obsługujące darmowe `subscribeNewToken` i `subscribeMigration`. Subskrypcje transakcji poszczególnych tokenów wymagają klucza API — przy pustym `PUMPPORTAL_API_KEY` adapter oznacza ten kanał jako **`NOT_VERIFIED`**.
4. **Solana RPC Backfill (`rpc_backfill.py`):** Uzupełnianie luk slotów (`getSignaturesForAddress` + `getTransaction` z `maxSupportedTransactionVersion=0`) ograniczone własnym limiterem `RPC_BACKFILL_MAX_RPS=2.0`, tak aby nie wyczerpać limitów działających botów.
5. **Pośrednik `pfproxy`:** Bezpośrednie zapytania do `frontend-api-v3.pump.fun` są zablokowane walidatorem `allow_direct_pumpfun_frontend_api=False` (ryzyko blokady 429 całego IP serwera); dopuszczalny budżet przez `pfproxy` wynosi maksymalnie `0.5 RPS`.
6. **Archiwa dzienne (`legacy_import.py`):** Eksporty `RRRR-MM-DD.tar.gz` ładowane wyłącznie jako `ingest_mode=BACKFILL` z `availability_ts=None`.

---

## 7. Zakres obsługiwanych instrukcji i rejestr dekoderów

Wersjonowany rejestr w `data/program_registry.py` i `data/idl_registry.py`:
- **Pump.fun (`6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P`) — `VERIFIED_EMPIRICAL`:**
  - Wyprowadzanie PDA krzywej `["bonding-curve", mint]` poza krzywą Ed25519 (`derive_bonding_curve_pda`),
  - Dekodowanie konta krzywej (`206 B`: `virtual_token_reserves @8`, `virtual_sol_reserves @16`, `real_token_reserves @24`, `real_sol_reserves @32`, `token_total_supply @40`, `complete @48`),
  - Detekcja `"Instruction: Create"` / `"Instruction: CreateV2"`,
  - Dekodowanie zdarzenia Anchor `TradeEvent` (`bddb7fd34ee661ee`, `>=97 B`).
- **PumpSwap (`pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA`) — `VERIFIED_EMPIRICAL`:**
  - Dekodowanie konta puli (`>=203 B`: od offsetu `11` sześć 32-bajtowych kluczy publicznych `creator`, `base_mint`, `quote_mint`, `lp_mint`, `base_vault`, `quote_vault`),
  - Dekodowanie zdarzeń Anchor `BuyEvent` (`67f4521f2cf57777`) oraz `SellEvent` (`3e2f370aa503dc2a`, `>=184 B`) wraz z rezerwami puli po transakcji (`@48`, `@56`) i stawkami opłat (`lp_fee_bps @72`, `protocol_fee_bps @88`).
- **Meteora DAMM v2 (`cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG`) — `NOT_VERIFIED`:** osobny `MarketType.METEORA_DAMM_V2`.
- **Nierozpoznane instrukcje / dyskryminatory:** zachowywane w całości jako `instruction_type="UNKNOWN_INSTRUCTION"` z flagą `DataQualityFlag.UNKNOWN_INSTRUCTION` i surowym payloadem (brak cichego odrzucania danych).

---

## 8. Sposób działania collectora i Lifecycle Engine

Moduł `StreamRecorder` spina adaptery z `DurableEventBuffer`, `EventDeduplicator`, dekoderami i `LifecycleManager`:
1. Każda odebrana ramka otrzymuje `ts_recv` (UTC) i `process_monotonic_ns`, po czym trafia do trwałego bufora dyskowego `DurableEventBuffer` przed próbą zapisu do bazy.
2. `LifecycleManager` obserwuje każdy token **od momentu utworzenia (`0%` postępu krzywej)** — próg `20%` (`reached_20pct_curve=True`) jest zapisywany wyłącznie jako kamień milowy analityczny, bez odfiltrowywania tokenów, które nigdy nie osiągnęły `20%`.
3. Krzywe niestandardowe (np. `$PUMP`, `real_sol_reserves > 90 SOL` przy postępie `<50%` lub niezgodność inwariantu rezerw wirtualnych) otrzymują `is_non_standard_curve=True`, `MarketType.PUMP_NON_STANDARD_CURVE` i `bonding_curve_progress_pct=None`.
4. Przy migracji (`complete=True` lub zdarzenie migracji) stan tokena przechodzi z `BONDING_CURVE` do `GRADUATED`, instancja rynku `bc:<mint>` zostaje zamknięta (`status="MIGRATED"`), a dla puli PumpSwap otwierana jest odrębna instancja `pumpswap:<pool_address>` (`MarketType.PUMPSWAP_AMM`), dzięki czemu szeregi cenowe i płynnościowe obu rynków nigdy nie są łączone.

---

## 9. Sposób odzyskiwania danych (Awaria bazy i luki strumienia)

- **Awaria PostgreSQL:** `AsyncSpoolFlushWorker` korzysta z `RetryManager` (exponential backoff z pełnym jitterem) i `CircuitBreaker`. Dopóki baza jest niedostępna, nowe zdarzenia są dopisywane do segmentów `spool_XXXXXX.jsonl` na dysku bez dopisywania potwierdzeń do `spool.ack.jsonl`. Po powrocie bazy bufor opróżnia zaległe rekordy w dokładnej kolejności bez duplikatów kanonicznych.
- **Zerwanie WebSocket / przeskok slotu:** `CheckpointManager` wykrywa nieciągłość slotów lub rozłączenie i rejestruje rekord `CoverageGapModel(recovery_status="GAP_DETECTED")`. `RecoveryManager` zleca `RpcBackfill` pobranie brakującego przedziału slotów w ramach budżetu RPS, normalizuje je z `IngestMode.BACKFILL` (`availability_ts=None`), deduplikuje przez `EventDeduplicator` i aktualizuje status luki na `RECOVERED`, `PARTIAL` (gdy przekroczono limit zapytań na lukę) lub `UNRECOVERABLE`.

---

## 10. Łańcuch timestampów (`TimestampEnvelope`)

Pełny opis w `docs/TIMESTAMP_POLICY.md`. Każde zdarzenie przechowuje 21 pól proweniencji czasowej i indeksowej:
- Indeksy: `slot`, `tx_index`, `instruction_index`, `inner_instruction_index`, `event_index`
- Znaczniki czasu UTC: `ts_chain` (wyłącznie ze źródła on-chain / zdarzenia Anchor, z jawnym `ts_chain_source`), `ts_published`, `ts_recv`, `ts_indicator`, `ts_signal`
- Zarezerwowane pola wykonania Etapu 1+: `ts_exec_submit`, `ts_exec_landed`, `ts_exec_finalized` (na Etapie 0 wymuszone `None`)
- Metadane procesu i jakości: `process_monotonic_ns`, `collector_instance_id`, `boot_id`, `ingest_mode`, `commitment`, `data_quality`, `availability_ts`

Zasada twarda: nieznane timestampy pozostają `None` (nigdy nie są kopiowane z `ts_recv`), a dla `IngestMode.BACKFILL` podanie niepustego `availability_ts` rzuca `ValidationError`.

---

## 11. Mechanizm deduplikacji

1. **Warstwa audytowa (`raw_events`):** każda wiadomość od każdego dostawcy otrzymuje unikalny wpis `RawEventModel` (dwa źródła tego samego zdarzenia = dwa wiersze w `raw_events`).
2. **Warstwa kanoniczna (`event_keys` + `chain_events` / `swap_events`):** klucz główny budowany przez `CanonicalEventKey.build`:
   - `EXACT_4TUPLE`: `signature:instruction_index:inner_instruction_index:event_index`,
   - `SIGNATURE_EVENT_INDEX`: gdy brak indeksów instrukcji, lecz znany jest `event_index`,
   - `API_ORDINAL_SURROGATE`: dla rekordów API/PumpPortal po `(signature, side, quote_amount_raw)`,
   - `PAYLOAD_HASH_SURROGATE`: skrót SHA-256 ładunku przy braku indeksów.
3. **Pojednanie adresów tradera (Pułapka 1A.7.3):** gdy to samo zdarzenie swap dociera z API (z adresem relayera `trader_api`, np. `HTVZVEQM...`) oraz z łańcucha (z adresem rzeczywistego użytkownika `trader`), deduplikator zachowuje jeden kanoniczny swap z wypełnionymi oboma polami `trader` i `trader_api`.

---

## 12. Wyniki wszystkich testów (Test 1 – Test 12 + Linters)

Lokalne uruchomienie na Pythonie (`pytest`, `ruff`, `mypy`):
- **`ruff check alpha_scalper`:** `All checks passed!` (`0` błędów).
- **`mypy --config-file pyproject.toml ...`:** `Success: no issues found` (`0` błędów w pakietach źródłowych i testach).
- **`pytest alpha_scalper/tests -v`:** **`27 passed, 2 skipped` w `2.94s`** (2 testy pominięte lokalnie to warianty `TEST_REAL_POSTGRES=1`, ponieważ lokalny daemon Docker Desktop na stacji roboczej Windows był wyłączony; oba wykonują się automatycznie na żywych kontenerach `timescaledb` i `redis` w `.github/workflows/alpha_ci.yml`).
- **`pytest PUMPFUN_ALPHA_RESEARCH_V2_2/tests -q -W ignore`:** **`250 passed`**.

| Test obowiązkowy (Sekcja 15) | Plik testowy | Status lokalny / CI |
|---|---|---|
| **Test 1 — Docker & Migracje** | `tests/integration/test_docker_and_migrations.py` | Walidacja Compose + migracji SQL `001`–`004` + CRUD: **PASS** lokalnie; żywy start kontenerów `timescaledb` + `redis` + `collector`: wykonywany w `alpha_ci.yml` Job 2. |
| **Test 2 — Timestamp integrity** | `tests/test_data_integrity.py` | **PASS** (21 pól UTC, brak podstawiania `None`, separacja `LIVE` vs `BACKFILL`, blokada `ts_exec_*`). |
| **Test 3 — Collector** | `tests/integration/test_collector_dedup_and_recovery.py` | **PASS** (`StreamRecorder` + wstrzyknięty WS + `MOCK` + zapis `RawEvent`/`ChainEvent`/`SwapEvent` + `CheckpointManager`). |
| **Test 4 — Deduplikacja** | `tests/integration/test_collector_dedup_and_recovery.py` | **PASS** (2 dostawców -> 2 `raw_events`, 1 `chain_events`/`event_keys`, jawne `dedup_confidence`). |
| **Test 5 — Awaria bazy** | `tests/integration/test_collector_dedup_and_recovery.py` | **PASS** (wyłączenie DB -> zapis SHA-256 w spoolu bez ack -> przywrócenie DB -> pełny drenaż z `0` duplikatów + detekcja uszkodzeń i limitu dysku; wariant na żywym Postgresie w `alpha_ci.yml`). |
| **Test 6 — Awaria WebSocket/Geyser** | `tests/integration/test_collector_dedup_and_recovery.py` | **PASS** (rozłączenie slot `100..108` -> `GAP_DETECTED` -> `RecoveryManager` + `RpcBackfill` -> `RECOVERED` oraz `PARTIAL`). |
| **Test 7 — Lifecycle** | `tests/unit/test_lifecycle_and_reserves.py` | **PASS** (`0%` -> próg analityczny `20%` -> migracja `GRADUATED` -> PumpSwap w osobnej instancji rynku + detekcja krzywych niestandardowych). |
| **Test 8 — Unknown instructions** | `tests/unit/test_decoders_and_traps.py` | **PASS** (nieznany dyskryminator zachowany z surowym payloadem jako `UNKNOWN_INSTRUCTION`; `"Log truncated"` -> `LOG_TRUNCATED`). |
| **Test 9 — Research** | `tests/unit/test_research_pipeline.py` | **PASS** (`+50%`, `dump`, MFE/MAE, Executable vs MTM, niezmienniczość cech względem mutacji przyszłych cen, blokada cen z `(t0, t0+delay)`, separacja reżimów). |
| **Test 10 — Bezpieczeństwo** | `tests/unit/test_settings_and_security.py` | **PASS** (skan plików pod kątem kluczy prywatnych/API/śledzonego `.env`, brak `execution/` i `risk/`, filtr `SecretMaskingFilter`, twarda blokada `TRADING_ENABLED=False`). |
| **Test 11 — Pułapki z 1A.7 (regresja)** | `tests/unit/test_decoders_and_traps.py` | **PASS** (wielopulowa trasa `Rings`, nie-WSOL `quote_mint`, `trader` vs `trader_api`, oraz **`100.0%` zgodności** dekodera binarnego z 25 rzeczywistymi transakcjami `pump_amm` z archiwum `2026-12-02`). |
| **Test 12 — Brak wpływu na istniejący system** | `tests/unit/test_settings_and_security.py` + `V2_2/tests` | **PASS** (`250/250` testów `V2_2` przechodzi, `0` zmodyfikowanych plików poza `alpha_scalper/` i `.github/workflows/alpha_*.yml`, blokada bezpośredniego API pump.fun). |

---

## 13. Zidentyfikowane braki i ograniczenia

1. **Helius LaserStream Mainnet (`BLOCKED`):** wymaga planu Business/Professional — bez decyzji właściciela o planie pełny strumień Geyser gRPC na Mainnecie nie jest aktywny.
2. **Budżet kredytów Helius dla `logsSubscribe` na całym programie Pump.fun (`NOT_VERIFIED` w trybie 72h):** przy ~33 754 tx/min stały pobór wymaga potwierdzenia limitu kredytów obecnego planu Helius przed przełączeniem `HELIUS_WS_PROGRAM_SUBSCRIBE_ENABLED=true` na VPS.
3. **Wolny RAM i dysk hosta VPS (`NOT_VERIFIED` do uruchomienia `alpha_diag.yml`):** istniejący `diag.yml` na gałęzi `main` raportuje `docker stats` kontenerów (`924.5 MiB` RSS), ale nie wypisuje `free -m` ani `df -h` hosta; pomiar dodano w `.github/workflows/alpha_diag.yml` (`task=host_resources`).
4. **PumpPortal transakcje per token (`NOT_VERIFIED`):** płatne API (brak klucza `PUMPPORTAL_API_KEY`); działają darmowe strumienie nowych tokenów i migracji.
5. **Dekoder Meteora DAMM v2 oraz historyczna weryfikacja opłaty `1.25%` krzywej (`NOT_VERIFIED`):** celowo niezgadywane, oznaczone jawnie w rejestrze.

---

## 14. Rzeczywiste pokrycie rynku i wyniki badania `BACKFILL` (`2026-12-03.tar.gz`)

Przeprowadzono pełny import i analizę rzeczywistego eksportu dziennego `2026-12-03.tar.gz` (`66.4 MB`, `798` przetworzonych plików, `0` odrzuconych wierszy):
- Zaimportowano: **`165`** tokenów z taśm migracyjnych, **`956`** instancji rynkowych, **`295 424`** transakcji swap (`8 928` na krzywej wiązania, `166 404` na PumpSwap AMM, pozostałe na Meteora/Raydium), **`1 208 742`** ticków strumienia cenowego oraz **`56 619`** rzeczywistych wycen wykonania Jupitera (`quotes.jsonl`).
- Wszystkie **`87 749`** wpisów z `decisions.jsonl` sprzed `2026-12-05T00:00:00Z` zostało automatycznie oznaczonych `excluded_from_outcome_labels=True` (`0` dopuszczonych do etykiet wynikowych).
- Rzadkość świec (`empty_bar_ratio`): średni udział pustych interwałów wyniósł **`80.1%` dla `15s`**, **`73.9%` dla `1m`** oraz **`56.9%` dla `5m`** (dokładnie potwierdzając obserwację z Sekcji 13.2 o ~80% pustych świec 15-sekundowych).
- Wyniki hipotez `H1`–`H7` i kompozytu `>=3/7` (po uwzględnieniu opóźnienia wykonania `3.0s`, wpływu na cenę wykalibrowanego na `quotes.jsonl` oraz opłaty sieciowej `0.00011 SOL` na nogę):
  - Na `PUMPSWAP_AMM` średnie stopy zwrotu netto po kosztach mieszczą się w przedziale od `-30.90%` do `+5.56%`, a ich 95% przedziały ufności bootstrap na poziomie tokenów w pełni nakładają się na losowe wejście (`[-38.14%, +12.23%]`).
  - Na `METEORA_DAMM_V2` mediana kohorty `DUMP` po 5 minutach wynosi `-99.98%` (potwierdzając masowe rugi pul spoza pump.fun z Sekcji 1A.8).
  - Dodatnie wyniki bazowe na wycinku `PUMP_BONDING_CURVE` w archiwum `migrations/` wynikają wyłącznie z **błędu przeżywalności (survivorship bias)** taśm `migrations/`, które rejestrowały wyłącznie tokeny już zmigrowane — nawet na tej próbie żadna z hipotez `H1`–`H7` nie pokonała istotnie losowego wejścia, a silnik nadał wszystkim wierszom uczciwy werdykt **`NO_EDGE_BACKFILL_CHAIN_TS_ONLY`**.

---

## 15. Instrukcja uruchomienia (Lokalnie, Docker, VPS oraz test 48–72h)

### Lokalnie (tryb bezpieczny `MOCK`)
```bash
cd alpha_scalper
cp .env.example .env
python main.py check --healthcheck-only --mock
python main.py collect --mode MOCK --duration-s 10
```

### Lokalnie / Serwerowo przez Docker Compose
```bash
cd alpha_scalper
cp .env.example .env
# Uzupełnij silne hasła POSTGRES_PASSWORD i REDIS_PASSWORD w alpha_scalper/.env
docker compose -p alpha_scalper -f docker-compose.yml up -d --build
docker compose -p alpha_scalper -f docker-compose.yml exec collector python scripts/initialize_db.py
docker compose -p alpha_scalper -f docker-compose.yml exec collector python scripts/check_connections.py
```

### Diagnostyka VPS, Wdrożenie i Walidacja Techniczna 48–72h (Sekcja 17)
1. Po scaleniu PR do `main` uruchom ręcznie workflow **`.github/workflows/alpha_diag.yml`** z parametrem `task=host_resources`, aby zmierzyć wolny RAM (`free -m`), wolny dysk (`df -h`) oraz długości kluczy `${#SOLANA_RPC}` i `${#SOLANA_WS}`.
2. Jeżeli serwer posiada `>= 1536 MiB` wolnego RAM i `>= 15 GiB` wolnego dysku, uruchom ręcznie **`.github/workflows/alpha_deploy.yml`** (wdraża izolowany stos w `/opt/alpha_scalper` bez dotykania `/opt/pumpfun`). W przeciwnym razie workflow bezpiecznie przerwie start ze statusem `BLOCKED_INSUFFICIENT_VPS_RESOURCES` (wówczas należy podpiąć osobny wolumen/VPS).
3. Pozostaw collector na obserwacji technicznej przez **48–72 godziny** (`TRADING_ENABLED=false`), monitorując przez `alpha_diag.yml` (`alpha_status`, `pumpfun_impact_check`): ciągłość sesji, brak wzrostu `r429` w `pfproxy /_stats`, odsetek `LOG_TRUNCATED`, zużycie dysku przez `raw_events` oraz zużycie kredytów Helius. Po potwierdzeniu stabilności technicznej 72h kontynuuj zbieranie pełnego rynku (bez survivorship bias) przez **30–90 dni** przed jakąkolwiek oceną skuteczności strategii.

---

## 16. Instrukcja zatrzymania collectora

Łagodne zatrzymanie z opróżnieniem niepotwierdzonych rekordów z `DurableEventBuffer`:
```bash
cd alpha_scalper
python main.py stop --wait-s 15
# lub w środowisku Docker Compose:
docker compose -p alpha_scalper -f docker-compose.yml stop collector
```

---

## 17. Instrukcja uruchomienia badań

```bash
cd alpha_scalper
# 1. Walidacja syntetyczna (zero zależności zewnętrznych):
python main.py research --synthetic

# 2. Import archiwum dziennego BACKFILL i pełne badanie Polars + DuckDB:
python main.py import-legacy --path /sciezka/do/2026-12-03.tar.gz --parquet-out data_store/backfill_pq
python main.py research --parquet-dir data_store/backfill_pq --dataset-mode BACKFILL

# 3. Eksport paczki badawczej (Parquet + DuckDB + manifest):
python main.py export
```

---

## 18. Status przygotowania Etapu 1

- Schemat bazy danych zawiera zarezerwowane puste tabele `wallets`, `wallet_relationships`, `features`, `signals`, `trades` (`001_initial_schema.sql`).
- Istniejący mechanizm pamięci portfeli Bota V3 (`PUMPFUN_ALPHA_RESEARCH_V2_2/tools/v3_bot.py`) został udokumentowany w `docs/LEGACY_SYSTEM.md` bez przedwczesnej implementacji profilowania Smart Money czy sygnałów handlowych.
- Przejście do Etapu 1 wymaga uprzedniego zakończenia 48–72h walidacji technicznej collectora `LIVE` oraz zebrania reprezentatywnej próby pełnego rynku (od `0%` krzywej, bez survivorship bias).

---

## 19. Co przejęto z `PUMPFUN_ALPHA_RESEARCH` i jak to zweryfikowano

Pełne zestawienie w `docs/LEGACY_SYSTEM.md`:
- Przejęto i zweryfikowano empirycznie (`VERIFIED_EMPIRICAL`) identyfikatory programów, wyprowadzanie PDA `["bonding-curve", mint]` (`price_stream.py`), układy bajtowe konta krzywej (`curve_bot.py:decode_curve_full`) i puli PumpSwap (`price_stream.py:decode_pool`), dyskryminatory zdarzeń Anchor (`chain_feed.py:decode_event`) oraz protokół subskrypcji PumpPortal (`chain_feed.py:pp_loop`).
- Dekoder binarny `alpha_scalper` przetestowano regresyjnie na 25 prawdziwych transakcjach `pump_amm` wyekstrahowanych z `2026-12-02.tar.gz` (`tests/fixtures/real_migration_samples.json`, w tym pulach z nie-WSOL `quote_mint` i relayerem `HTVZVEQM...`), uzyskując **`100.0%` zgodności** kwot bazowych, kwot kwotowanych i strony transakcji.

---

## 20. Wpływ na istniejący system (Zasoby i limity API)

- **Kod i wdrożenia:** `0` zmodyfikowanych plików w `PUMPFUN_ALPHA_RESEARCH_V1`, `V2`, `V2_1`, `V2_2`, głównym `docker-compose.yml`, `deploy/nginx.conf` oraz `.github/workflows/{deploy,diag,ci}.yml` (gotowy fragment konfiguracji menu `<nav>` i `nginx.conf` do opcjonalnego wklejenia przez właściciela zamieszczono w `docs/ARCHITECTURE.md`, tak aby merge tego PR nie wywołał przebudowy ani restartu działających botów na `/opt/pumpfun`).
- **Testy regresyjne:** `250 passed` w `PUMPFUN_ALPHA_RESEARCH_V2_2/tests`.
- **Pomiar bazowy VPS przed i po audycie (`diag.yml`):** 16 kontenerów `pumpfun-*` zużywa `924.5 MiB` RSS, `pfproxy /_stats` wykazuje `r429: 6` (bez wzrostu), `chainfeed /_stats` wykazuje `trusted: true, match_recent: 1.0`. ALPHA SCALPER posiada twardą blokadę bezpośrednich zapytań do `frontend-api-v3.pump.fun` oraz niezależne budżety RPS dla Helius i `pfproxy`.
