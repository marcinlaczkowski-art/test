"""Mandatory Test 2 — Timestamp & Financial Data Integrity."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from data.event_deduplicator import EventDeduplicator
from data.helius_websocket_adapter import HeliusWebSocketAdapter
from data.models import (
    ChainEventModel,
    CommitmentLevel,
    DataQualityFlag,
    IngestMode,
    MarketLifecycleEventModel,
    MarketState,
    MarketType,
    RawEventModel,
    ReserveSnapshotModel,
    SwapEventModel,
    SwapSide,
    TimestampEnvelope,
    TokenModel,
)
from data.program_registry import PUMP_PROGRAM_ID, WSOL_MINT
from data.transaction_decoder import TransactionDecoder
from tests.conftest import make_pubkey, make_signature


def test_timestamp_envelope_preserves_all_fields_and_utc() -> None:
    """All TimestampEnvelope provenance fields are preserved and normalized to UTC."""
    cet = timezone(timedelta(hours=2))
    ts_chain_cet = datetime(2026, 12, 5, 14, 0, 0, tzinfo=cet)
    ts_pub_cet = datetime(2026, 12, 5, 14, 0, 1, tzinfo=cet)
    ts_recv_utc = datetime(2026, 12, 5, 12, 0, 2, tzinfo=UTC)
    ts_ind_utc = datetime(2026, 12, 5, 12, 0, 3, tzinfo=UTC)
    ts_sig_utc = datetime(2026, 12, 5, 12, 0, 4, tzinfo=UTC)

    env = TimestampEnvelope(
        slot=310_000_123,
        tx_index=4,
        instruction_index=1,
        inner_instruction_index=2,
        event_index=0,
        ts_chain=ts_chain_cet,
        ts_published=ts_pub_cet,
        ts_recv=ts_recv_utc,
        ts_indicator=ts_ind_utc,
        ts_signal=ts_sig_utc,
        ts_exec_submit=None,
        ts_exec_landed=None,
        ts_exec_finalized=None,
        process_monotonic_ns=987_654_321,
        collector_instance_id="alpha-collector-01",
        boot_id="boot-abc",
        ingest_mode=IngestMode.LIVE,
        commitment=CommitmentLevel.CONFIRMED,
        data_quality=DataQualityFlag.CLEAN,
        availability_ts=None,
        ts_chain_source="block_time",
    )

    assert len(TimestampEnvelope.model_fields) == 21
    assert env.slot == 310_000_123
    assert env.tx_index == 4
    assert env.instruction_index == 1
    assert env.inner_instruction_index == 2
    assert env.event_index == 0
    assert env.ts_chain == datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    assert env.ts_chain is not None and env.ts_chain.tzinfo == UTC
    assert env.ts_published == datetime(2026, 12, 5, 12, 0, 1, tzinfo=UTC)
    assert env.ts_published is not None and env.ts_published.tzinfo == UTC
    assert env.ts_recv == ts_recv_utc
    assert env.ts_indicator == ts_ind_utc
    assert env.ts_signal == ts_sig_utc
    assert env.ts_exec_submit is None
    assert env.ts_exec_landed is None
    assert env.ts_exec_finalized is None
    assert env.process_monotonic_ns == 987_654_321
    assert env.collector_instance_id == "alpha-collector-01"
    assert env.boot_id == "boot-abc"
    assert env.ingest_mode == IngestMode.LIVE
    assert env.commitment == CommitmentLevel.CONFIRMED
    assert env.data_quality == DataQualityFlag.CLEAN
    # LIVE mode automatically sets availability_ts = ts_recv when omitted
    assert env.availability_ts == ts_recv_utc
    assert env.ts_chain_source == "block_time"


def test_naive_datetimes_rejected_across_all_domain_models() -> None:
    """Naive datetimes without tzinfo MUST raise ValidationError everywhere."""
    naive = datetime(2026, 12, 5, 12, 0, 0)
    aware = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
    mint = make_pubkey("naive-mint")
    sig = make_signature("naive-sig")

    with pytest.raises(ValidationError):
        TimestampEnvelope(
            ts_recv=naive,
            process_monotonic_ns=1,
            collector_instance_id="c1",
            boot_id="b1",
            ingest_mode=IngestMode.LIVE,
        )

    for field_name in ("ts_chain", "ts_published", "ts_indicator", "ts_signal", "availability_ts"):
        kwargs = {
            "ts_recv": aware,
            "process_monotonic_ns": 1,
            "collector_instance_id": "c1",
            "boot_id": "b1",
            "ingest_mode": IngestMode.LIVE,
            field_name: naive,
        }
        with pytest.raises(ValidationError):
            TimestampEnvelope.model_validate(kwargs)

    with pytest.raises(ValidationError):
        RawEventModel(
            id="r1",
            provider="helius_ws",
            event_type="logsNotification",
            payload={},
            payload_hash="abc",
            ts_recv=naive,
            ingest_mode=IngestMode.LIVE,
            collector_instance_id="c1",
            decoder_version="v2.1",
            created_at=aware,
        )

    with pytest.raises(ValidationError):
        ChainEventModel(
            event_key=f"{sig}:0:0:0",
            signature=sig,
            program_id=PUMP_PROGRAM_ID,
            event_type="PUMP_TRADE",
            ts_recv=naive,
            ingest_mode=IngestMode.LIVE,
            raw_payload_reference="r1",
        )

    with pytest.raises(ValidationError):
        TokenModel(mint=mint, first_seen_recv=naive)

    with pytest.raises(ValidationError):
        MarketLifecycleEventModel(
            mint=mint,
            old_state=MarketState.UNKNOWN,
            new_state=MarketState.BONDING_CURVE,
            ts_recv=naive,
            reason="create",
        )

    with pytest.raises(ValidationError):
        ReserveSnapshotModel(
            market_id=f"bc:{mint}",
            market_type=MarketType.PUMP_BONDING_CURVE,
            mint=mint,
            pool_address=mint,
            ts_recv=naive,
            quote_mint=WSOL_MINT,
            token_reserves=100,
            snapshot_type="BONDING_CURVE_ACCOUNT",
            reconstruction_status="VERIFIED_CURVE_ACCOUNT",
            decoder_version="v2.1",
        )


def test_unknown_timestamps_stay_none_never_substituted_from_ts_recv() -> None:
    """Missing ts_published and ts_chain MUST remain None and never fall back to ts_recv."""
    ts_recv = datetime(2026, 12, 5, 12, 30, 0, tzinfo=UTC)
    env = TimestampEnvelope(
        ts_chain=None,
        ts_published=None,
        ts_recv=ts_recv,
        process_monotonic_ns=123,
        collector_instance_id="alpha-collector-01",
        boot_id="boot-1",
        ingest_mode=IngestMode.LIVE,
    )
    assert env.ts_chain is None
    assert env.ts_published is None
    assert env.ts_chain_source is None
    assert env.availability_ts == ts_recv

    # TransactionDecoder with block_time=None and no Anchor event timestamp keeps ts_chain=None
    dec = TransactionDecoder()
    sig = make_signature("no-block-time")
    tx_res = dec.decode_logs_payload(
        signature=sig,
        logs=[
            f"Program {PUMP_PROGRAM_ID} invoke [1]",
            "Program log: Instruction: Create",
            f"Program {PUMP_PROGRAM_ID} success",
        ],
        slot=310_000_001,
        block_time=None,
        ts_recv=ts_recv,
        ingest_mode=IngestMode.LIVE,
    )
    assert tx_res.ts_chain is None
    assert tx_res.ts_chain_source is None
    assert len(tx_res.chain_events) == 1
    assert tx_res.chain_events[0].ts_chain is None
    assert tx_res.chain_events[0].ts_recv == ts_recv
    assert tx_res.chain_events[0].availability_ts == ts_recv

    # HeliusWebSocketAdapter keeps ts_published=None when provider doesn't supply one
    ws = HeliusWebSocketAdapter(mock_mode=True)
    raw = ws.handle_raw_message(
        '{"jsonrpc":"2.0","method":"logsNotification","params":{"subscription":1,"result":{"context":{"slot":100},"value":{"signature":"'
        + sig
        + '","logs":[]}}}}',
        ts_recv=ts_recv,
        ingest_mode=IngestMode.LIVE,
    )
    assert raw is not None
    assert raw.ts_published is None
    assert raw.ts_recv == ts_recv


def test_live_vs_backfill_availability_ts_and_stage0_exec_ts_locks() -> None:
    """LIVE sets availability_ts; BACKFILL forbids availability_ts; ts_exec_* forbidden in Stage 0."""
    aware = datetime(2026, 12, 5, 13, 0, 0, tzinfo=UTC)
    sig = make_signature("mode-sep")
    mint = make_pubkey("mode-mint")

    # BACKFILL without availability_ts succeeds
    bf_env = TimestampEnvelope(
        ts_chain=aware - timedelta(hours=2),
        ts_recv=aware,
        process_monotonic_ns=10,
        collector_instance_id="c1",
        boot_id="b1",
        ingest_mode=IngestMode.BACKFILL,
        availability_ts=None,
    )
    assert bf_env.availability_ts is None

    # BACKFILL with availability_ts raises ValidationError across models & deduplicator
    with pytest.raises(ValidationError, match="BACKFILL"):
        TimestampEnvelope(
            ts_recv=aware,
            process_monotonic_ns=10,
            collector_instance_id="c1",
            boot_id="b1",
            ingest_mode=IngestMode.BACKFILL,
            availability_ts=aware,
        )

    with pytest.raises(ValidationError, match="BACKFILL"):
        ChainEventModel(
            event_key=f"{sig}:0:0:0",
            signature=sig,
            program_id=PUMP_PROGRAM_ID,
            event_type="PUMP_TRADE",
            ts_recv=aware,
            ingest_mode=IngestMode.BACKFILL,
            availability_ts=aware,
            raw_payload_reference="raw-1",
        )

    with pytest.raises(ValidationError, match="BACKFILL"):
        SwapEventModel(
            signature=sig,
            event_key=f"{sig}:0:0:0",
            mint=mint,
            market_id=f"bc:{mint}",
            market_type=MarketType.PUMP_BONDING_CURVE,
            pool_address=f"bc:{mint}",
            program_id=PUMP_PROGRAM_ID,
            instruction_type="PUMP_TRADE",
            side=SwapSide.BUY,
            quote_mint=WSOL_MINT,
            quote_amount_raw=1_000_000_000,
            quote_amount_ui=Decimal("1"),
            token_amount_raw=1_000_000,
            token_amount_ui=Decimal("1"),
            price=Decimal("1"),
            ts_recv=aware,
            availability_ts=aware,
            decoder_version="v2.1",
            ingest_mode=IngestMode.BACKFILL,
        )

    dedup = EventDeduplicator()
    with pytest.raises(ValueError, match="BACKFILL"):
        dedup.ingest(
            provider="solana_rpc_backfill",
            signature=sig,
            event_type="PUMP_TRADE",
            payload={},
            ts_recv=aware,
            ingest_mode=IngestMode.BACKFILL,
            availability_ts=aware,
        )

    # Stage 0 forbids populating any ts_exec_* field
    for exec_field in ("ts_exec_submit", "ts_exec_landed", "ts_exec_finalized"):
        with pytest.raises(ValidationError, match="ts_exec_"):
            TimestampEnvelope.model_validate(
                {
                    "ts_recv": aware,
                    "process_monotonic_ns": 1,
                    "collector_instance_id": "c1",
                    "boot_id": "b1",
                    "ingest_mode": IngestMode.LIVE,
                    exec_field: aware,
                }
            )


def test_swap_event_rejects_float_raw_financial_amounts() -> None:
    """Financial raw token/lamport amounts must be exact ints, never floats or bools."""
    aware = datetime(2026, 12, 5, 13, 0, 0, tzinfo=UTC)
    mint = make_pubkey("int-mint")
    sig = make_signature("int-sig")

    with pytest.raises(ValidationError, match="exact integer"):
        SwapEventModel(
            signature=sig,
            event_key=f"{sig}:0:0:0",
            mint=mint,
            market_id=f"bc:{mint}",
            market_type=MarketType.PUMP_BONDING_CURVE,
            pool_address=f"bc:{mint}",
            program_id=PUMP_PROGRAM_ID,
            instruction_type="PUMP_TRADE",
            side=SwapSide.BUY,
            quote_mint=WSOL_MINT,
            quote_amount_raw=1.5,  # type: ignore[arg-type]
            quote_amount_ui=Decimal("1"),
            token_amount_raw=1_000_000,
            token_amount_ui=Decimal("1"),
            price=Decimal("1"),
            ts_recv=aware,
            decoder_version="v2.1",
            ingest_mode=IngestMode.LIVE,
        )
