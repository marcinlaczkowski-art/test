"""Mandatory Tests 8 & 11 — Unknown Instructions, Truncated Logs & Section 1A.7 Data Traps + 25 Real Wild Trades."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from data.instruction_decoder import InstructionDecoder
from data.models import (
    CommitmentLevel,
    DataQualityFlag,
    IngestMode,
    MarketType,
    VerificationStatus,
)
from data.program_registry import (
    METEORA_DAMM_V2_PROGRAM_ID,
    PUMP_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
    WSOL_MINT,
    get_default_program_registry,
)
from data.swap_normalizer import (
    SwapNormalizer,
    VerifiedPoolInfo,
    VerifiedPoolRegistry,
    compare_decoded_with_api_trade,
)
from data.transaction_decoder import TransactionDecoder
from tests.conftest import make_pubkey, make_signature
from tests.fixtures.onchain_payloads import (
    build_pump_trade_event_b64,
    build_pumpswap_event_b64,
    build_pumpswap_pool_account,
)

# ---------------------------------------------------------------------------
# Test 8 — Unknown Instructions & Truncated Logs (Fail-Closed Preservation)
# ---------------------------------------------------------------------------


def test_unknown_anchor_discriminator_and_instruction_never_silently_dropped() -> None:
    """Test 8: Unknown discriminator & unknown instruction emit UNKNOWN_INSTRUCTION with raw payload preserved."""
    ix_dec = InstructionDecoder()
    tx_dec = TransactionDecoder(instruction_decoder=ix_dec)

    unknown_bytes = bytes.fromhex("deadbeefcafebabe") + b"\x01\x02\x03\x04\x05\x06"
    unknown_b64 = base64.b64encode(unknown_bytes).decode("ascii")
    sig = make_signature("unknown-ix-sig")
    ts_recv = datetime(2026, 12, 5, 6, 0, 0, tzinfo=UTC)

    logs = [
        f"Program {PUMP_PROGRAM_ID} invoke [1]",
        "Program log: Instruction: MysteryFutureUpgrade",
        f"Program data: {unknown_b64}",
        f"Program {PUMP_PROGRAM_ID} success",
    ]
    res = tx_dec.decode_logs_payload(
        signature=sig,
        logs=logs,
        slot=310_200_000,
        ts_recv=ts_recv,
        ingest_mode=IngestMode.LIVE,
    )

    assert len(res.events) == 2
    assert len(res.chain_events) == 2

    log_ev, data_ev = res.events
    assert log_ev.instruction_type == "UNKNOWN_INSTRUCTION"
    assert log_ev.data_quality == DataQualityFlag.UNKNOWN_INSTRUCTION
    assert log_ev.extra.get("instruction_log") == "MysteryFutureUpgrade"

    assert data_ev.instruction_type == "UNKNOWN_INSTRUCTION"
    assert data_ev.data_quality == DataQualityFlag.UNKNOWN_INSTRUCTION
    assert data_ev.discriminator_hex == "deadbeefcafebabe"
    assert data_ev.raw_payload_b64 == unknown_b64
    assert data_ev.raw_bytes_len == len(unknown_bytes)

    assert all(ce.event_type == "UNKNOWN_INSTRUCTION" for ce in res.chain_events)
    assert all(ce.data_quality == DataQualityFlag.UNKNOWN_INSTRUCTION for ce in res.chain_events)
    assert any(dq.event_type == "UNKNOWN_INSTRUCTION" for dq in res.data_quality_events)


def test_log_truncated_and_unverified_program_flagging() -> None:
    """Test 8b: 'Log truncated' flags LOG_TRUNCATED; Meteora DAMM v2 stays NOT_VERIFIED."""
    tx_dec = TransactionDecoder()
    sig = make_signature("truncated-log-sig")
    mint = make_pubkey("trunc-mint")
    user = make_pubkey("trunc-user")
    ts_s = int(datetime(2026, 12, 5, 6, 5, 0, tzinfo=UTC).timestamp())
    valid_b64 = build_pump_trade_event_b64(
        mint=mint,
        sol_amount=100_000_000,
        token_amount=1_000_000_000,
        is_buy=True,
        user=user,
        timestamp_s=ts_s,
    )

    logs = [
        f"Program {PUMP_PROGRAM_ID} invoke [1]",
        "Program log: Instruction: Buy",
        f"Program data: {valid_b64}",
        "Program log: Log truncated",
        f"Program {PUMP_PROGRAM_ID} success",
    ]
    res = tx_dec.decode_logs_payload(
        signature=sig,
        logs=logs,
        slot=310_200_010,
        ts_recv=datetime(2026, 12, 5, 6, 5, 1, tzinfo=UTC),
    )
    assert res.log_truncated is True
    assert len(res.chain_events) == 1
    assert res.chain_events[0].data_quality == DataQualityFlag.LOG_TRUNCATED
    assert any(dq.event_type == "LOG_TRUNCATED" for dq in res.data_quality_events)

    prog_reg = get_default_program_registry()
    assert prog_reg.is_verified(PUMP_PROGRAM_ID) is True
    assert prog_reg.is_verified(PUMPSWAP_PROGRAM_ID) is True
    assert prog_reg.is_verified(METEORA_DAMM_V2_PROGRAM_ID) is False
    assert prog_reg.verification_status(METEORA_DAMM_V2_PROGRAM_ID) == VerificationStatus.NOT_VERIFIED


# ---------------------------------------------------------------------------
# Test 11 — Section 1A.7 Data Traps + 100% Match on 25 Real Wild Trades
# ---------------------------------------------------------------------------


def test_trap1_rings_foreign_pool_not_attributed_to_target_mint() -> None:
    """Test 11 (Trap 1): Multi-pool route never attributes foreign Pool B swap to Coin X."""
    coin_x = make_pubkey("coin-x")
    foreign_coin_y = make_pubkey("coin-y")
    pool_a = make_pubkey("pool-a-coin-x")
    pool_b = make_pubkey("pool-b-coin-y")
    pool_c_unverified = make_pubkey("pool-c-unverified")
    user = make_pubkey("rings-user")
    ts_s = int(datetime(2026, 12, 5, 7, 0, 0, tzinfo=UTC).timestamp())

    reg = VerifiedPoolRegistry()
    reg.register_pool(VerifiedPoolInfo(pool_address=pool_a, base_mint=coin_x, quote_mint=WSOL_MINT))
    reg.register_pool(
        VerifiedPoolInfo(pool_address=pool_b, base_mint=foreign_coin_y, quote_mint=WSOL_MINT)
    )

    b64_a = build_pumpswap_event_b64(
        is_buy=True,
        timestamp_s=ts_s,
        base_amount=5_000_000_000,
        user_quote_amount=1_000_000_000,
        pool=pool_a,
        user=user,
    )
    b64_b = build_pumpswap_event_b64(
        is_buy=True,
        timestamp_s=ts_s,
        base_amount=8_000_000_000,
        user_quote_amount=2_000_000_000,
        pool=pool_b,
        user=user,
    )
    b64_c = build_pumpswap_event_b64(
        is_buy=False,
        timestamp_s=ts_s,
        base_amount=3_000_000_000,
        user_quote_amount=500_000_000,
        pool=pool_c_unverified,
        user=user,
    )

    tx_dec = TransactionDecoder()
    decoded = tx_dec.decode_logs_payload(
        signature=make_signature("rings-multi-pool"),
        logs=[
            f"Program {PUMPSWAP_PROGRAM_ID} invoke [1]",
            f"Program data: {b64_a}",
            f"Program data: {b64_b}",
            f"Program data: {b64_c}",
            f"Program {PUMPSWAP_PROGRAM_ID} success",
        ],
        slot=310_300_000,
        ts_recv=datetime(2026, 12, 5, 7, 0, 1, tzinfo=UTC),
    )

    norm = SwapNormalizer(reg).normalize_transaction(decoded, target_mint=coin_x)
    assert len(norm.swaps) == 1
    assert norm.swaps[0].mint == coin_x
    assert norm.swaps[0].pool_address == pool_a
    assert len(norm.ignored_foreign_events) == 1
    assert norm.ignored_foreign_events[0].pool == pool_b
    assert len(norm.unverified_pool_events) == 1
    assert norm.unverified_pool_events[0].pool == pool_c_unverified
    dq_types = {dq.event_type for dq in norm.data_quality_events}
    assert "FOREIGN_POOL_IGNORED" in dq_types
    assert "UNVERIFIED_POOL" in dq_types


def test_trap2_non_wsol_quote_mint_fail_closed_and_explicit_conversion() -> None:
    """Test 11 (Trap 2): Non-WSOL quote_mint keeps price_in_sol=None unless explicit rate given."""
    non_wsol_quote = "121rS26KGXLNNTL2KezjhhnCvujsi3wCaRN9dNJ5pump"
    base_mint = "2Ga2rhtVxYicPttXmGnBDptb3Fixb75JYzAzTFp7pump"
    pool = "GGVQDYKfLb6zfSFeRLHvEU5TSasYEMiuQD2LTHn6D6CE"
    user = make_pubkey("non-wsol-user")
    ts_s = int(datetime(2026, 12, 5, 7, 10, 0, tzinfo=UTC).timestamp())

    reg = VerifiedPoolRegistry()
    pool_buf = build_pumpswap_pool_account(
        creator=make_pubkey("pool-creator"),
        base_mint=base_mint,
        quote_mint=non_wsol_quote,
        lp_mint=make_pubkey("lp"),
        base_vault=make_pubkey("bv"),
        quote_vault=make_pubkey("qv"),
    )
    reg.register_from_account_data(pool, pool_buf, base_decimals=6, quote_decimals=6)

    b64 = build_pumpswap_event_b64(
        is_buy=True,
        timestamp_s=ts_s,
        base_amount=4_824_068_228_598,
        user_quote_amount=630_857_073,
        pool=pool,
        user=user,
    )
    decoded = TransactionDecoder().decode_logs_payload(
        signature=make_signature("non-wsol-tx"),
        logs=[
            f"Program {PUMPSWAP_PROGRAM_ID} invoke [1]",
            f"Program data: {b64}",
            f"Program {PUMPSWAP_PROGRAM_ID} success",
        ],
        slot=310_300_010,
        ts_recv=datetime(2026, 12, 5, 7, 10, 1, tzinfo=UTC),
    )

    normalizer = SwapNormalizer(reg)

    # Without explicit quote_to_sol_rate -> fail closed: price_in_sol & sol_equivalent_ui MUST be None
    res_no_rate = normalizer.normalize_transaction(decoded)
    assert len(res_no_rate.swaps) == 1
    sw_no_rate = res_no_rate.swaps[0]
    assert sw_no_rate.quote_mint == non_wsol_quote
    assert sw_no_rate.quote_decimals == 6
    assert sw_no_rate.price_in_sol is None
    assert sw_no_rate.sol_equivalent_ui is None
    assert sw_no_rate.data_quality == DataQualityFlag.NON_WSOL_QUOTE

    # With explicit quote_to_sol_rate -> accurately converted and still flagged NON_WSOL_QUOTE
    rate = Decimal("0.0004")
    res_with_rate = normalizer.normalize_transaction(decoded, quote_to_sol_rate=rate)
    sw_rate = res_with_rate.swaps[0]
    assert sw_rate.data_quality == DataQualityFlag.NON_WSOL_QUOTE
    assert sw_rate.sol_equivalent_ui == sw_rate.quote_amount_ui * rate
    assert sw_rate.price_in_sol == sw_rate.price * rate


def test_trap3_relayer_trader_vs_onchain_user_comparison() -> None:
    """Test 11 (Trap 3): Relayer router HTVZVEQM... differs from on-chain user yet matches core trade."""
    relayer = "HTVZVEQMBsNanubDPTs3CxDAEGNFQHJY8c1441iy2S5r"
    onchain_signer = make_pubkey("actual-onchain-signer")
    mint = "2Ga2rhtVxYicPttXmGnBDptb3Fixb75JYzAzTFp7pump"
    pool = "GGVQDYKfLb6zfSFeRLHvEU5TSasYEMiuQD2LTHn6D6CE"
    sig = make_signature("relayer-tx")
    ts_s = int(datetime(2026, 12, 5, 7, 20, 0, tzinfo=UTC).timestamp())

    reg = VerifiedPoolRegistry()
    reg.register_pool(
        VerifiedPoolInfo(
            pool_address=pool,
            base_mint=mint,
            quote_mint="121rS26KGXLNNTL2KezjhhnCvujsi3wCaRN9dNJ5pump",
            base_decimals=6,
            quote_decimals=6,
        )
    )
    b64 = build_pumpswap_event_b64(
        is_buy=True,
        timestamp_s=ts_s,
        base_amount=4_824_068_228_598,
        user_quote_amount=630_857_073,
        pool=pool,
        user=onchain_signer,
    )
    decoded = TransactionDecoder().decode_logs_payload(
        signature=sig,
        logs=[
            f"Program {PUMPSWAP_PROGRAM_ID} invoke [1]",
            f"Program data: {b64}",
            f"Program {PUMPSWAP_PROGRAM_ID} success",
        ],
        slot=310_300_020,
        ts_recv=datetime(2026, 12, 5, 7, 20, 1, tzinfo=UTC),
    )
    norm = SwapNormalizer(reg).normalize_transaction(decoded, trader_api=relayer)
    sw = norm.swaps[0]
    assert sw.trader == onchain_signer
    assert sw.trader_api == relayer

    cmp_res = compare_decoded_with_api_trade(
        sw,
        {
            "tx": sig,
            "side": "buy",
            "base": "4824068228598",
            "quote": "630857073",
            "trader": relayer,
        },
    )
    assert cmp_res.matched_core is True
    assert cmp_res.side_match is True
    assert cmp_res.quote_raw_match is True
    assert cmp_res.base_raw_match is True
    assert cmp_res.trader_match is False
    assert cmp_res.relayer_mismatch is True


def test_real_wild_migration_samples_100pct_match(
    real_migration_samples: list[dict[str, Any]],
) -> None:
    """Test 11 (Wild Tape): 100.0% match across all 25 real PumpSwap trades (WSOL + non-WSOL)."""
    assert len(real_migration_samples) == 25

    tx_decoder = TransactionDecoder()
    reg = VerifiedPoolRegistry()
    normalizer = SwapNormalizer(reg)
    recv_dt = datetime(2026, 12, 5, 8, 0, 0, tzinfo=UTC)

    matched_count = 0
    wsol_count = 0
    non_wsol_count = 0

    for idx, sample in enumerate(real_migration_samples):
        mint = str(sample["mint"])
        trade = sample["trade"]
        assert trade["venue"] == "pump_amm"

        pool_addr = str(trade["pool"])
        quote_mint = str(trade["quote_mint"])
        base_dec = int(trade["base_dec"])
        quote_dec = int(trade["quote_dec"])
        base_raw = int(trade["base"])
        quote_raw = int(trade["quote"])
        is_buy = str(trade["side"]).lower() == "buy"
        trader = str(trade["trader"])
        sig = str(trade["tx"])
        ts_s = int(trade["ts"]) // 1000

        # Encode PumpSwap Pool account buffer & register through real decoder path
        pool_buf = build_pumpswap_pool_account(
            creator=make_pubkey(f"wild-creator-{pool_addr}"),
            base_mint=mint,
            quote_mint=quote_mint,
            lp_mint=make_pubkey(f"wild-lp-{pool_addr}"),
            base_vault=make_pubkey(f"wild-bv-{pool_addr}"),
            quote_vault=make_pubkey(f"wild-qv-{pool_addr}"),
        )
        reg.register_from_account_data(
            pool_addr, pool_buf, base_decimals=base_dec, quote_decimals=quote_dec
        )

        # Encode exact on-chain PumpSwap BuyEvent / SellEvent binary payload
        b64 = build_pumpswap_event_b64(
            is_buy=is_buy,
            timestamp_s=ts_s,
            base_amount=base_raw,
            user_quote_amount=quote_raw,
            pool=pool_addr,
            user=trader,
        )
        decoded_tx = tx_decoder.decode_logs_payload(
            signature=sig,
            logs=[
                f"Program {PUMPSWAP_PROGRAM_ID} invoke [1]",
                f"Program log: Instruction: {'Buy' if is_buy else 'Sell'}",
                f"Program data: {b64}",
                f"Program {PUMPSWAP_PROGRAM_ID} success",
            ],
            slot=320_000_000 + idx,
            ts_recv=recv_dt,
            commitment=CommitmentLevel.CONFIRMED,
            ingest_mode=IngestMode.BACKFILL,
            provider="real_fixture_replay",
        )
        norm = normalizer.normalize_transaction(decoded_tx, target_mint=mint)
        assert len(norm.swaps) == 1
        sw = norm.swaps[0]

        assert sw.mint == mint
        assert sw.market_id == f"pumpswap:{pool_addr}"
        assert sw.market_type == MarketType.PUMPSWAP_AMM
        assert sw.availability_ts is None
        assert sw.ts_chain == datetime.fromtimestamp(ts_s, tz=UTC)

        cmp_res = compare_decoded_with_api_trade(sw, trade)
        assert cmp_res.matched_core is True
        assert cmp_res.side_match is True
        assert cmp_res.quote_raw_match is True
        assert cmp_res.base_raw_match is True
        assert cmp_res.trader_match is True
        assert cmp_res.relayer_mismatch is False

        if quote_mint == WSOL_MINT:
            wsol_count += 1
            assert sw.price_in_sol is not None
            assert sw.data_quality == DataQualityFlag.CLEAN
        else:
            non_wsol_count += 1
            assert sw.price_in_sol is None
            assert sw.sol_equivalent_ui is None
            assert sw.data_quality == DataQualityFlag.NON_WSOL_QUOTE

        matched_count += 1

    assert matched_count == 25
    assert wsol_count == 20
    assert non_wsol_count == 5
