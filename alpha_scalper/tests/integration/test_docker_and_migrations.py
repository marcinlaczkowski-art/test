"""Mandatory Test 1 — Docker Compose Hardening, SQL Migrations, Hypertables & Live Repository CRUD."""

from __future__ import annotations

import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from config.settings import DatabaseConfig, RedisConfig
from data.models import (
    CanonicalEventKey,
    ChainEventModel,
    CollectorSessionModel,
    CommitmentLevel,
    CoverageGapModel,
    DataQualityEventModel,
    DataQualityFlag,
    IngestMode,
    MarketInstanceModel,
    MarketLifecycleEventModel,
    MarketState,
    MarketType,
    ProgramVersionModel,
    RawEventModel,
    ReserveSnapshotModel,
    SwapEventModel,
    SwapSide,
    TokenModel,
    VerificationStatus,
)
from data.program_registry import PUMP_PROGRAM_ID, PUMPSWAP_PROGRAM_ID, WSOL_MINT
from storage.postgres import DEFAULT_MIGRATIONS_DIR, InMemoryDatabase, PostgresDatabase, StorageBackend
from storage.redis_cache import InMemoryRedisCache, RedisBackend, RedisCache
from storage.repositories import (
    CoverageRepository,
    RawEventRepository,
    ReserveRepository,
    SwapRepository,
    TokenRepository,
)
from tests.conftest import ALPHA_SCALPER_ROOT, make_pubkey, make_signature

REQUIRED_MIGRATIONS = (
    "001_initial_schema.sql",
    "002_timescale_hypertables.sql",
    "003_indexes.sql",
    "004_research_schema.sql",
)

REQUIRED_HYPERTABLES = {
    "raw_events",
    "chain_events",
    "market_lifecycle_events",
    "swap_events",
    "reserve_snapshots",
}

REQUIRED_PLAIN_TABLES = {
    "event_keys",
    "tokens",
    "market_instances",
    "collector_sessions",
    "coverage_gaps",
    "data_quality_events",
    "program_versions",
    "schema_migrations",
    "research_runs",
    "research_cohort_summary",
    "wallets",
    "wallet_relationships",
    "features",
    "signals",
    "trades",
}


def _extract_compose_service_blocks(compose_text: str) -> dict[str, str]:
    """Extract top-level service blocks from docker-compose.yml without external YAML deps."""
    services: dict[str, str] = {}
    lines = compose_text.splitlines()
    in_services = False
    current_svc: str | None = None
    buf: list[str] = []

    for line in lines:
        if re.match(r"^services:\s*$", line):
            in_services = True
            continue
        if in_services and re.match(r"^[a-zA-Z0-9_-]+:\s*$", line):
            if current_svc is not None:
                services[current_svc] = "\n".join(buf)
                current_svc = None
                buf = []
            in_services = False
            continue
        if not in_services:
            continue
        svc_match = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line)
        if svc_match:
            if current_svc is not None:
                services[current_svc] = "\n".join(buf)
            current_svc = svc_match.group(1)
            buf = [line]
        elif current_svc is not None:
            buf.append(line)

    if current_svc is not None:
        services[current_svc] = "\n".join(buf)
    return services


async def _exercise_all_repositories(db: StorageBackend, *, unique_tag: str) -> None:
    """Exercise CRUD operations across all 5 repositories cleanly against `db`."""
    now = datetime.now(UTC).replace(microsecond=0)
    raw_repo = RawEventRepository(db)
    token_repo = TokenRepository(db)
    swap_repo = SwapRepository(db)
    reserve_repo = ReserveRepository(db)
    coverage_repo = CoverageRepository(db)

    mint = make_pubkey(f"repo-mint-{unique_tag}")
    pool = make_pubkey(f"repo-pool-{unique_tag}")
    trader_onchain = make_pubkey(f"repo-trader-{unique_tag}")
    trader_api = make_pubkey(f"repo-relayer-{unique_tag}")
    sig = make_signature(f"repo-sig-{unique_tag}")
    event_key_str = f"{sig}:0:0:0"

    # 1. RawEventRepository: raw_events + event_keys + chain_events
    raw_ev = RawEventModel(
        id=f"raw-{unique_tag}",
        provider="helius_ws",
        provider_message_id=f"msg-{unique_tag}",
        event_type="logsNotification",
        payload={"signature": sig, "slot": 310_000_050},
        payload_hash=f"hash-{unique_tag}",
        ts_recv=now,
        ts_published=None,
        slot=310_000_050,
        signature=sig,
        commitment=CommitmentLevel.CONFIRMED,
        ingest_mode=IngestMode.LIVE,
        collector_instance_id="test-collector",
        decoder_version="2.1.0-stage0",
        created_at=now,
    )
    assert await raw_repo.insert_raw_event(raw_ev) is True
    assert await raw_repo.insert_raw_event(raw_ev) is False  # idempotent on (id, ts_recv)
    fetched_raw = await raw_repo.list_raw_events(signature=sig, limit=10)
    assert len(fetched_raw) == 1
    assert fetched_raw[0].id == raw_ev.id

    canon_key = CanonicalEventKey.build(
        signature=sig,
        instruction_index=0,
        inner_instruction_index=0,
        event_index=0,
        first_seen_at=now,
        first_provider="helius_ws",
    )
    chain_ev = ChainEventModel(
        event_key=canon_key.event_key,
        signature=sig,
        slot=310_000_050,
        tx_index=1,
        instruction_index=0,
        inner_instruction_index=0,
        event_index=0,
        program_id=PUMPSWAP_PROGRAM_ID,
        event_type="PUMPSWAP_BUY",
        ts_chain=now - timedelta(seconds=1),
        ts_recv=now,
        commitment=CommitmentLevel.CONFIRMED,
        ingest_mode=IngestMode.LIVE,
        data_quality=DataQualityFlag.CLEAN,
        availability_ts=now,
        process_monotonic_ns=123456,
        collector_instance_id="test-collector",
        boot_id="boot-test",
        raw_payload_reference=raw_ev.id,
    )
    inserted_chain, returned_key = await raw_repo.insert_canonical_chain_event(canon_key, chain_ev)
    assert inserted_chain is True
    assert returned_key.event_key == canon_key.event_key

    dup_inserted, _ = await raw_repo.insert_canonical_chain_event(canon_key, chain_ev)
    assert dup_inserted is False
    chain_rows = await raw_repo.get_chain_events_by_signature(sig)
    assert len(chain_rows) == 1
    assert chain_rows[0].event_key == event_key_str

    # 2. TokenRepository: tokens + market_instances + market_lifecycle_events + program_versions
    token = TokenModel(
        mint=mint,
        creator=trader_onchain,
        name="TestToken",
        symbol="TST",
        decimals=6,
        creation_signature=sig,
        created_at_chain=now - timedelta(minutes=5),
        first_seen_recv=now - timedelta(minutes=5),
        current_market_state=MarketState.BONDING_CURVE,
        reached_20pct_curve=False,
        is_non_standard_curve=False,
    )
    stored_tok = await token_repo.upsert_token(token)
    assert stored_tok.mint == mint
    updated_tok = await token_repo.update_token_state(
        mint, MarketState.GRADUATED, reached_20pct_curve=True
    )
    assert updated_tok is not None
    assert updated_tok.current_market_state == MarketState.GRADUATED
    assert updated_tok.reached_20pct_curve is True

    bc_market = MarketInstanceModel(
        market_id=f"bc:{mint}",
        mint=mint,
        market_type=MarketType.PUMP_BONDING_CURVE,
        pool_address=None,
        bonding_curve_address=make_pubkey(f"bc-pda-{unique_tag}"),
        base_mint=mint,
        quote_mint=WSOL_MINT,
        start_slot=310_000_000,
        end_slot=310_000_049,
        start_time=now - timedelta(minutes=5),
        end_time=now,
        status="MIGRATED",
    )
    ps_market = MarketInstanceModel(
        market_id=f"pumpswap:{pool}",
        mint=mint,
        market_type=MarketType.PUMPSWAP_AMM,
        pool_address=pool,
        bonding_curve_address=bc_market.bonding_curve_address,
        base_mint=mint,
        quote_mint=WSOL_MINT,
        start_slot=310_000_050,
        start_time=now,
        status="ACTIVE",
    )
    await token_repo.upsert_market_instance(bc_market)
    await token_repo.upsert_market_instance(ps_market)
    mint_markets = await token_repo.get_markets_for_mint(mint)
    assert {m.market_id for m in mint_markets} == {f"bc:{mint}", f"pumpswap:{pool}"}

    lc_ev = MarketLifecycleEventModel(
        mint=mint,
        old_state=MarketState.BONDING_CURVE,
        new_state=MarketState.GRADUATED,
        slot=310_000_050,
        ts_chain=now - timedelta(seconds=1),
        ts_recv=now,
        reason="MIGRATED_TO_AMM",
        migration_signature=sig,
        bonding_curve_progress_pct=Decimal("100"),
        ingest_mode=IngestMode.LIVE,
    )
    await token_repo.insert_lifecycle_event(lc_ev)
    lc_rows = await token_repo.get_lifecycle_events(mint)
    assert len(lc_rows) == 1
    assert lc_rows[0].new_state == MarketState.GRADUATED

    pv = ProgramVersionModel(
        program_id=PUMP_PROGRAM_ID,
        version=f"test-v1-{unique_tag}",
        idl_hash="deadbeef" * 4,
        effective_from=now - timedelta(days=1),
        verified_at=now,
        source_documentation="test",
        decoder_status=VerificationStatus.VERIFIED_EMPIRICAL,
    )
    await token_repo.upsert_program_version(pv)
    got_pv = await token_repo.get_program_version(PUMP_PROGRAM_ID, pv.version)
    assert got_pv is not None and got_pv.decoder_status == VerificationStatus.VERIFIED_EMPIRICAL

    # 3. SwapRepository: insert + trader merge + query
    swap = SwapEventModel(
        signature=sig,
        event_key=event_key_str,
        mint=mint,
        market_id=f"pumpswap:{pool}",
        market_type=MarketType.PUMPSWAP_AMM,
        pool_address=pool,
        program_id=PUMPSWAP_PROGRAM_ID,
        instruction_type="PUMPSWAP_BUY",
        side=SwapSide.BUY,
        quote_mint=WSOL_MINT,
        quote_decimals=9,
        token_decimals=6,
        quote_amount_raw=500_000_000,
        quote_amount_ui=Decimal("0.5"),
        token_amount_raw=10_000_000_000,
        token_amount_ui=Decimal("10000"),
        sol_equivalent_ui=Decimal("0.5"),
        price=Decimal("0.00005"),
        price_in_sol=Decimal("0.00005"),
        trader=trader_onchain,
        trader_api=None,
        lp_fee_bps=20,
        protocol_fee_bps=5,
        ts_chain=now - timedelta(seconds=1),
        ts_recv=now,
        availability_ts=now,
        slot=310_000_050,
        decoder_version="2.1.0-stage0",
        commitment=CommitmentLevel.CONFIRMED,
        ingest_mode=IngestMode.LIVE,
        data_quality=DataQualityFlag.CLEAN,
    )
    assert await swap_repo.insert_swap(swap) is True
    assert await swap_repo.merge_traders(event_key_str, trader_api=trader_api) is True
    fetched_swap = await swap_repo.get_swap_by_event_key(event_key_str)
    assert fetched_swap is not None
    assert fetched_swap.trader == trader_onchain
    assert fetched_swap.trader_api == trader_api

    # 4. ReserveRepository: insert + get_latest_snapshot
    snap = ReserveSnapshotModel(
        market_id=f"pumpswap:{pool}",
        market_type=MarketType.PUMPSWAP_AMM,
        mint=mint,
        pool_address=pool,
        slot=310_000_050,
        ts_chain=now - timedelta(seconds=1),
        ts_recv=now,
        quote_mint=WSOL_MINT,
        real_sol_reserves=85_500_000_000,
        virtual_sol_reserves=None,
        token_reserves=199_990_000_000_000,
        virtual_token_reserves=None,
        supply_raw=None,
        bonding_curve_progress_pct=None,
        is_non_standard_curve=False,
        snapshot_type="PUMPSWAP_TX_EVENT",
        reconstruction_status="VERIFIED_TX_RESERVES",
        decoder_version="2.1.0-stage0",
        ingest_mode=IngestMode.LIVE,
    )
    await reserve_repo.insert_snapshot(snap)
    latest_snap = await reserve_repo.get_latest_snapshot(mint, market_type=MarketType.PUMPSWAP_AMM)
    assert latest_snap is not None
    assert latest_snap.real_sol_reserves == 85_500_000_000
    assert latest_snap.token_reserves == 199_990_000_000_000

    # 5. CoverageRepository: sessions + gaps + data_quality_events
    sess = CollectorSessionModel(
        session_id=f"sess-{unique_tag}",
        provider="helius_ws",
        started_at=now - timedelta(minutes=1),
        last_slot=310_000_050,
        last_signature=sig,
        last_event_ts=now,
        status="RUNNING",
        received_events=1,
        persisted_events=1,
    )
    await coverage_repo.upsert_session(sess)
    got_sess = await coverage_repo.get_session(sess.session_id)
    assert got_sess is not None and got_sess.last_slot == 310_000_050

    gap = CoverageGapModel(
        gap_id=f"gap-{unique_tag}",
        provider="helius_ws",
        start_slot=310_000_010,
        end_slot=310_000_020,
        detected_at=now,
        recovery_status="GAP_DETECTED",
        details={"reason": "test"},
    )
    await coverage_repo.upsert_gap(gap)
    got_gap = await coverage_repo.get_gap(gap.gap_id)
    assert got_gap is not None and got_gap.recovery_status == "GAP_DETECTED"

    dq_ev = DataQualityEventModel(
        event_type="GAP_DETECTED",
        severity="WARN",
        provider="helius_ws",
        mint=mint,
        slot=310_000_010,
        ts_recv=now,
        details={"gap_id": gap.gap_id},
    )
    dq_id = await coverage_repo.record_data_quality_event(dq_ev)
    assert dq_id >= 1
    dq_list = await coverage_repo.list_data_quality_events(mint=mint, limit=10)
    assert len(dq_list) >= 1


async def _exercise_redis_cache(cache: RedisBackend, *, unique_tag: str) -> None:
    """Exercise RedisCache / InMemoryRedisCache healthcheck, JSON, checkpoints, and seen_recently."""
    assert await cache.healthcheck() is True
    key = f"alpha_scalper:test:{unique_tag}"
    await cache.set_json(key, {"ok": True, "tag": unique_tag}, ttl_seconds=60)
    assert await cache.get_json(key) == {"ok": True, "tag": unique_tag}

    ckpt = {"last_slot": 310_000_050, "last_signature": f"sig-{unique_tag}"}
    await cache.set_checkpoint(f"test_prov_{unique_tag}", ckpt, ttl_seconds=60)
    assert await cache.get_checkpoint(f"test_prov_{unique_tag}") == ckpt

    assert await cache.seen_recently(f"ns-{unique_tag}", "item-1", ttl_seconds=60) is False
    assert await cache.seen_recently(f"ns-{unique_tag}", "item-1", ttl_seconds=60) is True


def test_docker_compose_hardening_and_pinned_images() -> None:
    """Test 1a: Verify docker-compose.yml pinned images, loopback Postgres, isolated Redis, UTC & limits."""
    compose_path = ALPHA_SCALPER_ROOT / "docker-compose.yml"
    assert compose_path.exists()
    compose_text = compose_path.read_text(encoding="utf-8")

    # Never use :latest anywhere in Compose
    assert ":latest" not in compose_text

    # Optional PyYAML validation when pyyaml is installed
    try:
        import yaml  # type: ignore[import-untyped]

        parsed: dict[str, Any] = yaml.safe_load(compose_text)
        assert set(parsed["services"].keys()) == {"timescaledb", "redis", "collector"}
        assert parsed["services"]["timescaledb"]["image"] == "timescale/timescaledb:2.17.2-pg16"
        assert parsed["services"]["redis"]["image"] == "redis:7.4.1-alpine"
        assert "ports" not in parsed["services"]["redis"]
        pg_ports = parsed["services"]["timescaledb"]["ports"]
        assert all(str(p).startswith("127.0.0.1:") for p in pg_ports)
    except ImportError:
        pass

    services = _extract_compose_service_blocks(compose_text)
    assert set(services.keys()) == {"timescaledb", "redis", "collector"}

    pg_block = services["timescaledb"]
    pg_non_comment = "\n".join(
        line for line in pg_block.splitlines() if not line.lstrip().startswith("#")
    )
    assert "timescale/timescaledb:2.17.2-pg16" in pg_non_comment
    assert "127.0.0.1:" in pg_non_comment
    assert "0.0.0.0" not in pg_non_comment
    assert "TZ: UTC" in pg_block
    assert "PGTZ: UTC" in pg_block
    assert "timezone=UTC" in pg_block
    assert "healthcheck:" in pg_block
    assert "mem_limit:" in pg_block
    assert "cpus:" in pg_block
    assert "max-size:" in pg_block and "max-file:" in pg_block

    redis_block = services["redis"]
    assert "redis:7.4.1-alpine" in redis_block
    assert not re.search(r"^\s+ports:\s*$", redis_block, re.MULTILINE)
    assert "--requirepass" in redis_block
    assert "TZ: UTC" in redis_block
    assert "healthcheck:" in redis_block
    assert "mem_limit:" in redis_block
    assert "cpus:" in redis_block
    assert "max-size:" in redis_block and "max-file:" in redis_block

    collector_block = services["collector"]
    assert 'TRADING_ENABLED: "false"' in collector_block
    assert 'SIGNING_ENABLED: "false"' in collector_block
    assert "TZ: UTC" in collector_block
    assert "healthcheck:" in collector_block
    assert "mem_limit:" in collector_block
    assert "cpus:" in collector_block
    assert "max-size:" in collector_block and "max-file:" in collector_block


def test_sql_migrations_exist_and_define_hypertables_indexes_and_plain_event_keys() -> None:
    """Test 1b: Validate all 4 SQL migrations define required tables, 5 hypertables, indexes & plain event_keys."""
    for filename in REQUIRED_MIGRATIONS:
        assert (DEFAULT_MIGRATIONS_DIR / filename).is_file(), f"Missing migration {filename}"

    sql_001 = (DEFAULT_MIGRATIONS_DIR / "001_initial_schema.sql").read_text(encoding="utf-8")
    sql_002 = (DEFAULT_MIGRATIONS_DIR / "002_timescale_hypertables.sql").read_text(encoding="utf-8")
    sql_003 = (DEFAULT_MIGRATIONS_DIR / "003_indexes.sql").read_text(encoding="utf-8")
    sql_004 = (DEFAULT_MIGRATIONS_DIR / "004_research_schema.sql").read_text(encoding="utf-8")

    all_schema_sql = f"{sql_001}\n{sql_004}"
    for table in REQUIRED_HYPERTABLES | REQUIRED_PLAIN_TABLES:
        assert re.search(
            rf"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+{re.escape(table)}\b",
            all_schema_sql,
            re.IGNORECASE,
        ), f"Missing CREATE TABLE IF NOT EXISTS {table}"

    # Verify all 5 hypertables are created idempotently with if_not_exists => TRUE
    for ht in REQUIRED_HYPERTABLES:
        assert re.search(
            rf"create_hypertable\(\s*'{re.escape(ht)}'\s*,\s*'ts_recv'.*?if_not_exists\s*=>\s*TRUE",
            sql_002,
            re.IGNORECASE | re.DOTALL,
        ), f"Missing idempotent create_hypertable for {ht}"

    # Verify event_keys remains a plain PostgreSQL table (never converted to hypertable)
    assert "create_hypertable(\n    'event_keys'" not in sql_002
    assert "'event_keys'" not in sql_002

    # Verify Section 11.9 index definitions exist in 003_indexes.sql
    for expected_idx in (
        "idx_swap_events_mint_ts_recv",
        "idx_reserve_snapshots_mint_ts_recv",
        "idx_market_lifecycle_mint_ts_recv",
        "idx_swap_events_pool_ts_recv",
        "idx_reserve_snapshots_pool_ts_recv",
        "idx_raw_events_signature",
        "idx_chain_events_signature",
        "idx_swap_events_signature",
        "idx_raw_events_slot",
        "idx_chain_events_slot",
        "idx_swap_events_slot",
        "idx_reserve_snapshots_slot",
        "idx_raw_events_event_type_ts_recv",
        "idx_chain_events_event_type_ts_recv",
        "idx_data_quality_events_type_ts_recv",
        "idx_raw_events_provider_ts_recv",
        "idx_data_quality_events_provider_ts_recv",
        "idx_swap_events_market_id_ts_recv",
        "idx_reserve_snapshots_market_id_ts_recv",
        "idx_tokens_current_market_state",
        "idx_market_lifecycle_new_state_ts_recv",
        "idx_tokens_creator",
    ):
        assert expected_idx in sql_003, f"Missing index {expected_idx} in 003_indexes.sql"


async def test_inmemory_migrations_idempotent_and_all_repositories_crud(
    in_memory_db: InMemoryDatabase,
    in_memory_redis: InMemoryRedisCache,
) -> None:
    """Test 1c: Migrations are idempotent on InMemoryDatabase and all 5 repos + Redis pass CRUD."""
    first = await in_memory_db.run_migrations()
    assert first == list(REQUIRED_MIGRATIONS)
    second = await in_memory_db.run_migrations()
    assert second == []

    tag = uuid.uuid4().hex[:8]
    await _exercise_all_repositories(in_memory_db, unique_tag=tag)
    await _exercise_redis_cache(in_memory_redis, unique_tag=tag)


@pytest.mark.skipif(
    os.environ.get("TEST_REAL_POSTGRES") != "1",
    reason="Set TEST_REAL_POSTGRES=1 with live TimescaleDB & Redis containers to run live integration.",
)
async def test_live_timescaledb_migrations_hypertables_redis_and_all_repos() -> None:
    """Test 1d: Live TimescaleDB + Redis verification (idempotent migrations, 5 hypertables, CRUD)."""
    db = PostgresDatabase(DatabaseConfig())
    await db.connect()
    try:
        assert await db.healthcheck() is True

        # Run migrations TWICE to prove idempotency (even if initialize_db.py ran earlier in CI)
        _ = await db.run_migrations()
        second_run = await db.run_migrations()
        assert second_run == []

        ht_rows = await db.fetch(
            "SELECT hypertable_name FROM timescaledb_information.hypertables ORDER BY hypertable_name;"
        )
        active_hypertables = {str(r["hypertable_name"]) for r in ht_rows}
        assert REQUIRED_HYPERTABLES.issubset(active_hypertables)
        assert "event_keys" not in active_hypertables

        ev_key_tbl = await db.fetchrow(
            """
            SELECT table_type
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = 'event_keys';
            """
        )
        assert ev_key_tbl is not None
        assert ev_key_tbl["table_type"] == "BASE TABLE"

        tag = f"ci-{uuid.uuid4().hex[:10]}"
        await _exercise_all_repositories(db, unique_tag=tag)
    finally:
        await db.close()

    # Verify RedisCache directly if reachable (e.g. inside container network or local mapped port).
    # In docker-compose.yml, Redis exposes zero host ports on purpose (Section 12), so when
    # pytest runs on the CI host runner we fall back to InMemoryRedisCache after confirming no host port.
    redis_cache = RedisCache(RedisConfig())
    connected_live_redis = False
    try:
        await redis_cache.connect()
        connected_live_redis = True
        await _exercise_redis_cache(redis_cache, unique_tag=uuid.uuid4().hex[:8])
    except Exception:
        assert not connected_live_redis
        compose_text = (Path(ALPHA_SCALPER_ROOT) / "docker-compose.yml").read_text(encoding="utf-8")
        redis_block = _extract_compose_service_blocks(compose_text)["redis"]
        assert not re.search(r"^\s+ports:\s*$", redis_block, re.MULTILINE)
        mem_cache = InMemoryRedisCache()
        await mem_cache.connect()
        await _exercise_redis_cache(mem_cache, unique_tag=uuid.uuid4().hex[:8])
        await mem_cache.close()
    finally:
        await redis_cache.close()
