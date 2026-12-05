"""Mandatory Tests 3, 4, 5, 6 — Collector, Deduplication, Outage Spool & Gap Recovery."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from config.settings import BufferConfig, CollectorConfig, DatabaseConfig, HeliusConfig, SolanaRpcConfig
from data.checkpoint_manager import CheckpointManager
from data.durable_event_buffer import (
    AsyncSpoolFlushWorker,
    DurableEventBuffer,
    SpoolCapacityExceededError,
    SpooledRecord,
)
from data.event_deduplicator import EventDeduplicator
from data.helius_websocket_adapter import HeliusWebSocketAdapter
from data.models import (
    CanonicalEventKey,
    ChainEventModel,
    CoverageGapModel,
    DataQualityEventModel,
    DataQualityFlag,
    DedupConfidence,
    IngestMode,
    MarketType,
    RawEventModel,
    SwapSide,
)
from data.program_registry import PUMP_PROGRAM_ID, PUMPSWAP_PROGRAM_ID, WSOL_MINT
from data.rpc_backfill import RpcBackfill
from data.stream_recorder import InMemoryRecorderStore, StreamRecorder
from data.swap_normalizer import VerifiedPoolInfo
from infrastructure.circuit_breaker import CircuitBreaker
from infrastructure.connection_manager import ConnectionManager
from infrastructure.data_quality_monitor import DataQualityMonitor
from infrastructure.recovery_manager import BackfillBatchResult, RecoveryManager
from infrastructure.retry_manager import RetryManager
from storage.postgres import InMemoryDatabase, PostgresDatabase
from storage.repositories import RawEventRepository
from tests.conftest import make_pubkey, make_signature
from tests.fixtures.onchain_payloads import (
    build_pump_trade_event_b64,
    build_pumpswap_event_b64,
)


class _InjectedWsTransport:
    """Minimal async WebSocket transport yielding predetermined frames."""

    def __init__(self, frames: list[str]) -> None:
        self._frames = list(frames)
        self.sent: list[str] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def recv(self) -> str:
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Test 3 — Collector End-to-End Ingestion & Checkpointing
# ---------------------------------------------------------------------------


async def test_stream_recorder_ingests_injected_ws_updates_checkpoint_and_stores(
    isolated_settings: Any,
    tmp_path: Path,
) -> None:
    """Test 3: Connect StreamRecorder to injected WS source, save Raw+Chain+Swap, update checkpoint."""
    mint = make_pubkey("collector-mint")
    pool = make_pubkey("collector-pool")
    user = make_pubkey("collector-user")
    sig_create = make_signature("collector-create")
    sig_ps = make_signature("collector-pumpswap")
    ts_s = int(datetime(2026, 12, 5, 1, 0, 0, tzinfo=UTC).timestamp())

    pump_b64 = build_pump_trade_event_b64(
        mint=mint,
        sol_amount=1_000_000_000,
        token_amount=20_000_000_000_000,
        is_buy=True,
        user=user,
        timestamp_s=ts_s,
    )
    ps_b64 = build_pumpswap_event_b64(
        is_buy=True,
        timestamp_s=ts_s + 5,
        base_amount=5_000_000_000,
        user_quote_amount=250_000_000,
        pool=pool,
        user=user,
    )

    frames = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": 101}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "logsNotification",
                "params": {
                    "subscription": 101,
                    "result": {
                        "context": {"slot": 310_000_100},
                        "value": {
                            "signature": sig_create,
                            "err": None,
                            "blockTime": ts_s,
                            "logs": [
                                f"Program {PUMP_PROGRAM_ID} invoke [1]",
                                "Program log: Instruction: Create",
                                f"Program data: {pump_b64}",
                                f"Program {PUMP_PROGRAM_ID} success",
                            ],
                        },
                    },
                },
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "logsNotification",
                "params": {
                    "subscription": 101,
                    "result": {
                        "context": {"slot": 310_000_101},
                        "value": {
                            "signature": sig_ps,
                            "err": None,
                            "blockTime": ts_s + 5,
                            "logs": [
                                f"Program {PUMPSWAP_PROGRAM_ID} invoke [1]",
                                "Program log: Instruction: Buy",
                                f"Program data: {ps_b64}",
                                f"Program {PUMPSWAP_PROGRAM_ID} success",
                            ],
                        },
                    },
                },
            }
        ),
    ]

    transport = _InjectedWsTransport(frames)
    helius_cfg = HeliusConfig(
        solana_ws=SecretStr("wss://mainnet.helius-rpc.com/?api-key=test-masked"),
        ws_program_subscribe_enabled=True,
        credit_ledger_path=tmp_path / "helius_ws_credit_ledger.json",
    )
    ws_adapter = HeliusWebSocketAdapter(
        helius_cfg,
        CollectorConfig(mode="LIVE_COLLECT"),
        mock_mode=False,
        transport_factory=lambda _url: transport,
    )
    ckpt_path = tmp_path / "checkpoints.json"
    ckpt_mgr = CheckpointManager(ckpt_path)
    spool = DurableEventBuffer(BufferConfig(spool_dir=tmp_path / "spool", min_free_disk_mb=128))
    store = InMemoryRecorderStore()

    recorder = StreamRecorder(
        isolated_settings,
        helius_ws=ws_adapter,
        checkpoint_manager=ckpt_mgr,
        durable_buffer=spool,
        storage_sink=store,
    )
    recorder.swap_normalizer.pool_registry.register_pool(
        VerifiedPoolInfo(
            pool_address=pool,
            base_mint=mint,
            quote_mint=WSOL_MINT,
            base_decimals=6,
            quote_decimals=9,
        )
    )

    async for raw_ev in ws_adapter.stream_events(max_events=2):
        res = recorder.process_raw_message(raw_ev)
        await store.persist_batch(res)

    assert len(transport.sent) == 2  # Pump.fun + PumpSwap logsSubscribe
    assert ws_adapter.metrics.subscription_acks == 1
    assert len(store.raw_events) == 2
    assert len(store.chain_events) == 3  # Create + PUMP_TRADE + PUMPSWAP_BUY
    assert len(store.swaps) == 2
    assert {s.market_type for s in store.swaps} == {
        MarketType.PUMP_BONDING_CURVE,
        MarketType.PUMPSWAP_AMM,
    }

    ckpt = ckpt_mgr.get_checkpoint("helius_ws")
    assert ckpt is not None
    assert ckpt["last_slot"] == 310_000_101
    assert ckpt["last_signature"] == sig_ps
    assert ckpt_path.exists()

    # Also verify built-in offline mock session completes cleanly
    mock_recorder = StreamRecorder(isolated_settings)
    summary = await mock_recorder.run_mock_session(max_events=4, include_pumpportal=True)
    assert summary.session.status == "COMPLETED"
    assert summary.raw_events_processed == 6
    assert summary.chain_events_emitted >= 4


# ---------------------------------------------------------------------------
# Test 4 — Cross-Provider Deduplication & Surrogate Confidence Fallback
# ---------------------------------------------------------------------------


async def test_cross_provider_deduplication_and_surrogate_confidence(
    in_memory_db: InMemoryDatabase,
) -> None:
    """Test 4: Same event from two providers stores 2 RawEvents and 1 canonical ChainEvent/event_key."""
    raw_repo = RawEventRepository(in_memory_db)
    dedup = EventDeduplicator()
    sig = make_signature("dedup-sig")
    mint = make_pubkey("dedup-mint")
    pool = make_pubkey("dedup-pool")
    onchain_trader = make_pubkey("dedup-onchain-user")
    relayer_trader = make_pubkey("dedup-relayer-api")
    ts_recv = datetime(2026, 12, 5, 2, 0, 0, tzinfo=UTC)
    ts_chain = datetime(2026, 12, 5, 1, 59, 59, tzinfo=UTC)

    res_ws = dedup.ingest(
        provider="helius_ws",
        signature=sig,
        event_type="PUMPSWAP_BUY",
        payload={"source": "helius_ws", "signature": sig, "slot": 310_000_200},
        ts_recv=ts_recv,
        ts_chain=ts_chain,
        slot=310_000_200,
        instruction_index=0,
        inner_instruction_index=1,
        event_index=0,
        program_id=PUMPSWAP_PROGRAM_ID,
        ingest_mode=IngestMode.LIVE,
        mint=mint,
        market_id=f"pumpswap:{pool}",
        market_type=MarketType.PUMPSWAP_AMM,
        pool_address=pool,
        side=SwapSide.BUY,
        quote_mint=WSOL_MINT,
        quote_amount_raw=500_000_000,
        token_amount_raw=1_000_000_000,
        price=Decimal("0.0005"),
        trader=onchain_trader,
    )
    res_bf = dedup.ingest(
        provider="solana_rpc_backfill",
        signature=sig,
        event_type="PUMPSWAP_BUY",
        payload={"source": "rpc_backfill", "signature": sig, "slot": 310_000_200},
        ts_recv=ts_recv + timedelta(seconds=2),
        ts_chain=ts_chain,
        slot=310_000_200,
        instruction_index=0,
        inner_instruction_index=1,
        event_index=0,
        program_id=PUMPSWAP_PROGRAM_ID,
        ingest_mode=IngestMode.BACKFILL,
        availability_ts=None,
        mint=mint,
        market_id=f"pumpswap:{pool}",
        market_type=MarketType.PUMPSWAP_AMM,
        pool_address=pool,
        side=SwapSide.BUY,
        quote_mint=WSOL_MINT,
        quote_amount_raw=500_000_000,
        token_amount_raw=1_000_000_000,
        price=Decimal("0.0005"),
        trader_api=relayer_trader,
    )

    assert res_ws.is_duplicate is False
    assert res_bf.is_duplicate is True
    assert res_ws.canonical_key.dedup_confidence == DedupConfidence.EXACT_4TUPLE
    assert res_ws.canonical_key.event_key == res_bf.canonical_key.event_key
    assert dedup.canonical_event_count() == 1
    assert dedup.canonical_swap_count() == 1
    assert res_bf.swap_event is not None
    assert res_bf.swap_event.trader == onchain_trader
    assert res_bf.swap_event.trader_api == relayer_trader
    assert res_bf.dual_trader_reconciled is True

    # Persist both RawEventModels and attempt inserting canonical ChainEventModel twice
    assert await raw_repo.insert_raw_event(res_ws.raw_event) is True
    assert await raw_repo.insert_raw_event(res_bf.raw_event) is True
    ins_1, _ = await raw_repo.insert_canonical_chain_event(res_ws.canonical_key, res_ws.chain_event)
    ins_2, _ = await raw_repo.insert_canonical_chain_event(res_bf.canonical_key, res_bf.chain_event)

    assert ins_1 is True
    assert ins_2 is False
    assert len(in_memory_db.raw_events) == 2
    assert len(in_memory_db.chain_events) == 1
    assert len(in_memory_db.event_keys) == 1

    # Missing-index surrogate key fallback MUST explicitly lower dedup_confidence
    sig_no_idx = make_signature("surrogate-sig")
    res_api_surrogate = dedup.ingest(
        provider="pumpportal",
        signature=sig_no_idx,
        event_type="token_trade",
        payload={"tx": sig_no_idx, "side": "buy"},
        ts_recv=ts_recv,
        instruction_index=None,
        inner_instruction_index=None,
        event_index=None,
        side=SwapSide.BUY,
        quote_amount_raw=250_000_000,
    )
    assert res_api_surrogate.canonical_key.dedup_confidence == DedupConfidence.API_ORDINAL_SURROGATE
    assert res_api_surrogate.canonical_key.dedup_confidence != DedupConfidence.EXACT_4TUPLE

    sig_hash_only = make_signature("hash-only-sig")
    res_hash_surrogate = dedup.ingest(
        provider="pumpportal",
        signature=sig_hash_only,
        event_type="unknown",
        payload={"raw": "opaque"},
        ts_recv=ts_recv,
        instruction_index=None,
        inner_instruction_index=None,
        event_index=None,
    )
    assert res_hash_surrogate.canonical_key.dedup_confidence == DedupConfidence.PAYLOAD_HASH_SURROGATE

    sig_ev_idx = make_signature("ev-idx-only-sig")
    res_ev_idx = dedup.ingest(
        provider="helius_ws",
        signature=sig_ev_idx,
        event_type="PUMP_TRADE",
        payload={"ok": 1},
        ts_recv=ts_recv,
        instruction_index=None,
        inner_instruction_index=None,
        event_index=0,
    )
    assert res_ev_idx.canonical_key.dedup_confidence == DedupConfidence.SIGNATURE_EVENT_INDEX


# ---------------------------------------------------------------------------
# Test 5 — DB Outage, Durable Spool Checksums, Corruption & Disk Guard
# ---------------------------------------------------------------------------


async def test_database_outage_durable_spool_recovery_and_guards(
    in_memory_db: InMemoryDatabase,
    tmp_path: Path,
) -> None:
    """Test 5: Outage writes to SHA-256 disk spool without ack; recovery inserts 100% with 0 dups."""
    spool_dir = tmp_path / "spool_outage"
    corrupt_alerts: list[DataQualityEventModel] = []
    buffer = DurableEventBuffer(
        BufferConfig(spool_dir=spool_dir, max_spool_disk_mb=16, min_free_disk_mb=128, fsync_every_n=1),
        on_corrupt=corrupt_alerts.append,
    )
    raw_repo = RawEventRepository(in_memory_db)

    async def persist_batch(batch: list[SpooledRecord]) -> list[int]:
        acked: list[int] = []
        for rec in batch:
            raw_ev = RawEventModel.model_validate(rec.payload["raw_event"])
            chain_ev = ChainEventModel.model_validate(rec.payload["chain_event"])
            key = CanonicalEventKey.model_validate(rec.payload["canonical_key"])
            await raw_repo.insert_raw_event(raw_ev)
            await raw_repo.insert_canonical_chain_event(key, chain_ev)
            acked.append(rec.spool_seq_id)
        return acked

    breaker = CircuitBreaker(name="db_outage_test", failure_threshold=2, recovery_timeout_s=0.05)
    retry = RetryManager(base_delay=0.001, max_delay=0.005, max_retries=1)
    worker = AsyncSpoolFlushWorker(
        buffer,
        persist_batch,
        batch_size=10,
        flush_interval_s=0.05,
        retry_manager=retry,
        circuit_breaker=breaker,
    )

    # Simulate DB outage BEFORE flush
    in_memory_db.set_available(False)
    base_ts = datetime(2026, 12, 5, 3, 0, 0, tzinfo=UTC)
    expected_keys: set[str] = set()
    for i in range(5):
        sig = make_signature(f"outage-sig-{i}")
        raw_id = f"raw-outage-{i}"
        raw_ev = RawEventModel(
            id=raw_id,
            provider="helius_ws",
            event_type="logsNotification",
            payload={"idx": i, "sig": sig},
            payload_hash=f"h-{i}",
            ts_recv=base_ts + timedelta(seconds=i),
            slot=310_000_300 + i,
            signature=sig,
            ingest_mode=IngestMode.LIVE,
            collector_instance_id="c1",
            decoder_version="2.1.0-stage0",
            created_at=base_ts + timedelta(seconds=i),
        )
        key = CanonicalEventKey.build(
            signature=sig,
            instruction_index=0,
            inner_instruction_index=0,
            event_index=0,
            first_seen_at=raw_ev.ts_recv,
            first_provider="helius_ws",
        )
        chain_ev = ChainEventModel(
            event_key=key.event_key,
            signature=sig,
            slot=raw_ev.slot,
            instruction_index=0,
            inner_instruction_index=0,
            event_index=0,
            program_id=PUMP_PROGRAM_ID,
            event_type="PUMP_TRADE",
            ts_recv=raw_ev.ts_recv,
            ingest_mode=IngestMode.LIVE,
            availability_ts=raw_ev.ts_recv,
            raw_payload_reference=raw_id,
        )
        expected_keys.add(key.event_key)
        spooled = buffer.append(
            "chain_bundle",
            {"raw_event": raw_ev, "chain_event": chain_ev, "canonical_key": key},
            event_id=raw_id,
        )
        assert spooled.verify_checksum() is True

    with pytest.raises(ConnectionError):
        await worker.flush_once()

    # Events were NOT prematurely acknowledged and DB remains empty
    assert len(buffer.replay_unacknowledged()) == 5
    assert len(in_memory_db.raw_events) == 0

    # Re-enable DB & allow breaker recovery timeout to elapse
    in_memory_db.set_available(True)
    await asyncio.sleep(0.06)
    drained = await worker.drain()
    assert drained == 5
    assert len(buffer.replay_unacknowledged()) == 0
    assert len(in_memory_db.raw_events) == 5
    assert len(in_memory_db.chain_events) == 5
    assert set(in_memory_db.event_keys.keys()) == expected_keys

    # Idempotency check: re-draining does not add duplicates
    assert await worker.drain() == 0
    assert len(in_memory_db.chain_events) == 5

    # Corrupt spool line detection (bad JSON + checksum tamper)
    seg_files = sorted(spool_dir.glob("spool_*.jsonl"))
    assert len(seg_files) >= 1
    with seg_files[0].open("a", encoding="utf-8") as fh:
        fh.write("{corrupt-json-line\n")
        tampered = {
            "spool_seq_id": 999,
            "enqueued_at_utc": base_ts.isoformat(),
            "event_kind": "test",
            "payload": {"tampered": True},
            "sha256": "0" * 64,
        }
        fh.write(json.dumps(tampered) + "\n")

    recovered, corrupt_found = buffer.recover_unacknowledged()
    assert recovered == []
    assert len(corrupt_found) == 2
    assert all(ev.event_type == "CORRUPT_SPOOL_RECORD" for ev in corrupt_found)
    # Segment with corruption is never deleted by compaction
    assert buffer.compact_acknowledged() == []

    # Disk limit guard (SpoolCapacityExceededError)
    tiny_dir = tmp_path / "spool_tiny"
    tiny_buf = DurableEventBuffer(
        BufferConfig(spool_dir=tiny_dir, max_spool_disk_mb=16, min_free_disk_mb=128),
        max_spool_disk_mb=0.001,  # ~1 KB cap
        min_free_disk_mb=0.0,
    )
    with pytest.raises(SpoolCapacityExceededError):
        for idx in range(20):
            tiny_buf.append("big_event", {"idx": idx, "blob": "x" * 256})


@pytest.mark.skipif(
    os.environ.get("TEST_REAL_POSTGRES") != "1",
    reason="Set TEST_REAL_POSTGRES=1 to test durable spool recovery into live TimescaleDB.",
)
async def test_live_postgres_outage_spool_recovery(tmp_path: Path) -> None:
    """Test 5 (Live TimescaleDB): Failing writer -> disk spool -> live Postgres recovery with 0 dups."""
    db = PostgresDatabase(DatabaseConfig())
    await db.connect()
    try:
        await db.run_migrations()
        raw_repo = RawEventRepository(db)
        buffer = DurableEventBuffer(
            BufferConfig(spool_dir=tmp_path / "pg_spool", max_spool_disk_mb=16, min_free_disk_mb=128)
        )

        db_up = False
        tag = uuid.uuid4().hex[:8]
        base_ts = datetime.now(UTC).replace(microsecond=0)
        sigs: list[str] = []

        async def persist_batch(batch: list[SpooledRecord]) -> list[int]:
            if not db_up:
                raise ConnectionError("Simulated Postgres outage")
            acked: list[int] = []
            for rec in batch:
                raw_ev = RawEventModel.model_validate(rec.payload["raw_event"])
                chain_ev = ChainEventModel.model_validate(rec.payload["chain_event"])
                key = CanonicalEventKey.model_validate(rec.payload["canonical_key"])
                await raw_repo.insert_raw_event(raw_ev)
                await raw_repo.insert_canonical_chain_event(key, chain_ev)
                acked.append(rec.spool_seq_id)
            return acked

        worker = AsyncSpoolFlushWorker(buffer, persist_batch, batch_size=10, flush_interval_s=0.05)

        for i in range(3):
            sig = make_signature(f"pg-outage-{tag}-{i}")
            sigs.append(sig)
            raw_id = f"pg-raw-{tag}-{i}"
            raw_ev = RawEventModel(
                id=raw_id,
                provider="helius_ws",
                event_type="logsNotification",
                payload={"tag": tag, "i": i},
                payload_hash=f"pgh-{tag}-{i}",
                ts_recv=base_ts + timedelta(seconds=i),
                slot=310_000_500 + i,
                signature=sig,
                ingest_mode=IngestMode.LIVE,
                collector_instance_id="ci-collector",
                decoder_version="2.1.0-stage0",
                created_at=base_ts + timedelta(seconds=i),
            )
            key = CanonicalEventKey.build(
                signature=sig,
                instruction_index=0,
                inner_instruction_index=0,
                event_index=0,
                first_seen_at=raw_ev.ts_recv,
                first_provider="helius_ws",
            )
            chain_ev = ChainEventModel(
                event_key=key.event_key,
                signature=sig,
                slot=raw_ev.slot,
                instruction_index=0,
                inner_instruction_index=0,
                event_index=0,
                program_id=PUMP_PROGRAM_ID,
                event_type="PUMP_TRADE",
                ts_recv=raw_ev.ts_recv,
                ingest_mode=IngestMode.LIVE,
                availability_ts=raw_ev.ts_recv,
                raw_payload_reference=raw_id,
            )
            buffer.append(
                "pg_bundle",
                {"raw_event": raw_ev, "chain_event": chain_ev, "canonical_key": key},
            )

        with pytest.raises(ConnectionError):
            await worker.flush_once()
        assert len(buffer.replay_unacknowledged()) == 3

        db_up = True
        assert await worker.drain() == 3
        assert len(buffer.replay_unacknowledged()) == 0

        for sig in sigs:
            chain_rows = await raw_repo.get_chain_events_by_signature(sig)
            assert len(chain_rows) == 1
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Test 6 — WebSocket Disconnect, GAP_DETECTED, RPC Backfill & PARTIAL Cap
# ---------------------------------------------------------------------------


async def test_disconnect_gap_detected_and_rpc_backfill_recovery(tmp_path: Path) -> None:
    """Test 6: Disconnect slots 100..109 -> GAP_DETECTED -> RpcBackfill -> RECOVERED & PARTIAL."""
    ckpt_mgr = CheckpointManager(tmp_path / "gap_ckpt.json")
    dq_mon = DataQualityMonitor()
    dedup = EventDeduplicator()
    conn_mgr = ConnectionManager(helius_max_rps=100.0, rpc_backfill_max_rps=100.0)

    t0 = datetime(2026, 12, 5, 4, 0, 0, tzinfo=UTC)
    assert ckpt_mgr.observe_slot("helius_ws", 99, signature=make_signature("s99"), ts_recv=t0) is None
    assert (
        ckpt_mgr.observe_slot(
            "helius_ws", 100, signature=make_signature("s100"), ts_recv=t0 + timedelta(seconds=1)
        )
        is None
    )

    ckpt_mgr.on_disconnect("helius_ws", ts=t0 + timedelta(seconds=2))
    gap = ckpt_mgr.observe_slot(
        "helius_ws", 109, signature=make_signature("s109"), ts_recv=t0 + timedelta(seconds=10)
    )
    assert gap is not None
    assert gap.recovery_status == "GAP_DETECTED"
    assert gap.start_slot == 101
    assert gap.end_slot == 108

    dq_mon.record_gap_detected("helius_ws", gap=gap)
    clean_before, reasons = dq_mon.is_window_research_clean(
        make_pubkey("any-mint"), t0, t0 + timedelta(seconds=20)
    )
    assert clean_before is False
    assert any("GAP_DETECTED" in r for r in reasons)

    # Mock Solana RPC returning 2 missed transactions inside [101..108]
    mint = make_pubkey("gap-mint")
    user = make_pubkey("gap-user")
    sig_103 = make_signature("slot-103")
    sig_107 = make_signature("slot-107")
    tx_ts = int((t0 + timedelta(seconds=4)).timestamp())
    b64_103 = build_pump_trade_event_b64(
        mint=mint,
        sol_amount=1_000_000_000,
        token_amount=10_000_000_000_000,
        is_buy=True,
        user=user,
        timestamp_s=tx_ts,
    )
    b64_107 = build_pump_trade_event_b64(
        mint=mint,
        sol_amount=500_000_000,
        token_amount=4_000_000_000_000,
        is_buy=False,
        user=user,
        timestamp_s=tx_ts + 2,
    )

    tx_map = {
        sig_103: {
            "slot": 103,
            "blockTime": tx_ts,
            "transaction": {"signatures": [sig_103]},
            "meta": {
                "err": None,
                "logMessages": [
                    f"Program {PUMP_PROGRAM_ID} invoke [1]",
                    "Program log: Instruction: Buy",
                    f"Program data: {b64_103}",
                    f"Program {PUMP_PROGRAM_ID} success",
                ],
            },
        },
        sig_107: {
            "slot": 107,
            "blockTime": tx_ts + 2,
            "transaction": {"signatures": [sig_107]},
            "meta": {
                "err": None,
                "logMessages": [
                    f"Program {PUMP_PROGRAM_ID} invoke [1]",
                    "Program log: Instruction: Sell",
                    f"Program data: {b64_107}",
                    f"Program {PUMP_PROGRAM_ID} success",
                ],
            },
        },
    }

    async def mock_rpc_call(method: str, params: list[Any]) -> Any:
        if method == "getSignaturesForAddress":
            return [
                {"signature": sig_107, "slot": 107},
                {"signature": sig_103, "slot": 103},
            ]
        if method == "getTransaction":
            return tx_map.get(params[0])
        raise ValueError(f"Unexpected RPC method {method}")

    rpc_backfill = RpcBackfill(
        rpc_config=SolanaRpcConfig(backfill_max_rps_budget=25.0, max_signatures_per_gap=50),
        rpc_caller=mock_rpc_call,
    )
    rec_mgr = RecoveryManager(
        connection_manager=conn_mgr,
        deduplicator=dedup,
        data_quality_monitor=dq_mon,
        checkpoint_manager=ckpt_mgr,
    )

    async def backfill_via_rpc(
        g: CoverageGapModel, start_slot: int, end_slot: int
    ) -> BackfillBatchResult:
        bf_res = await rpc_backfill.backfill_address_gap(
            PUMP_PROGRAM_ID,
            gap_id=g.gap_id,
            provider=g.provider,
            start_slot=start_slot,
            end_slot=end_slot,
            detected_at=g.detected_at,
        )
        events_out: list[dict[str, Any]] = []
        for cev in bf_res.chain_events:
            events_out.append(
                {
                    "provider": rpc_backfill.PROVIDER_NAME,
                    "signature": cev.signature,
                    "event_type": cev.event_type,
                    "slot": cev.slot,
                    "instruction_index": cev.instruction_index,
                    "inner_instruction_index": cev.inner_instruction_index,
                    "event_index": cev.event_index,
                    "program_id": cev.program_id,
                    "ts_chain": cev.ts_chain,
                    "ts_recv": cev.ts_recv,
                    "data_quality": cev.data_quality,
                    "payload": {"recovered": True, "slot": cev.slot},
                }
            )
        return BackfillBatchResult(
            events=events_out,
            complete=(bf_res.gap.recovery_status == "RECOVERED"),
        )

    outcome = await rec_mgr.recover_gap(gap, backfill_via_rpc)
    assert outcome.gap.recovery_status == "RECOVERED"
    assert outcome.gap.recovered_at is not None
    assert outcome.fetched_count == 2
    assert outcome.deduplicated_count == 2
    for res in outcome.results:
        assert res.chain_event.ingest_mode == IngestMode.BACKFILL
        assert res.chain_event.availability_ts is None
        assert res.chain_event.data_quality == DataQualityFlag.GAP_RECOVERED

    clean_after, _ = dq_mon.is_window_research_clean(
        mint, t0, t0 + timedelta(seconds=20)
    )
    assert clean_after is True

    # Test PARTIAL when RpcBackfill max_signatures_per_gap cap is exceeded
    async def mock_many_sigs_rpc(method: str, params: list[Any]) -> Any:
        if method == "getSignaturesForAddress":
            return [
                {"signature": sig_107, "slot": 107},
                {"signature": sig_103, "slot": 103},
                {"signature": make_signature("slot-102"), "slot": 102},
                {"signature": make_signature("slot-101"), "slot": 101},
            ]
        if method == "getTransaction":
            return tx_map.get(params[0], tx_map[sig_103])
        return None

    capped_backfill = RpcBackfill(
        rpc_config=SolanaRpcConfig(backfill_max_rps_budget=25.0, max_signatures_per_gap=2),
        rpc_caller=mock_many_sigs_rpc,
    )
    partial_res = await capped_backfill.backfill_address_gap(
        PUMP_PROGRAM_ID,
        gap_id="gap-capped",
        start_slot=101,
        end_slot=108,
    )
    assert partial_res.truncated_by_budget is True
    assert partial_res.gap.recovery_status == "PARTIAL"
    assert partial_res.transactions_fetched == 2

    # And RecoveryManager marks PARTIAL when incomplete/missing slots reported
    partial_gap = CoverageGapModel(
        gap_id="gap-partial-test",
        provider="helius_ws",
        start_slot=201,
        end_slot=205,
        detected_at=t0,
        recovery_status="GAP_DETECTED",
    )
    partial_outcome = await rec_mgr.recover_gap(
        partial_gap,
        lambda _g, _s, _e: BackfillBatchResult(events=[], complete=False, missing_slots=[203]),
    )
    assert partial_outcome.gap.recovery_status == "PARTIAL"
