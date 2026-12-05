"""Mandatory Test 7 — Market Lifecycle State Machine & Reserve Reconstruction."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from config.settings import LifecycleConfig
from data.instruction_decoder import DecodedAnchorEvent
from data.lifecycle_manager import LifecycleManager
from data.models import (
    IngestMode,
    MarketState,
    MarketType,
    SwapEventModel,
    SwapSide,
)
from data.program_registry import (
    PUMP_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
    WSOL_MINT,
    derive_bonding_curve_pda,
    is_on_ed25519_curve,
)
from data.program_registry import (
    b58decode as reg_b58decode,
)
from data.reserve_reconstructor import (
    INITIAL_REAL_TOKEN_RESERVES,
    INITIAL_VIRTUAL_SOL_RESERVES,
    INITIAL_VIRTUAL_TOKEN_RESERVES,
    ReserveReconstructor,
    decode_bonding_curve_account,
)
from data.swap_normalizer import VerifiedPoolInfo
from tests.conftest import make_pubkey, make_signature
from tests.fixtures.onchain_payloads import build_bonding_curve_account


def test_full_token_lifecycle_from_0pct_without_20pct_collection_filter() -> None:
    """Test 7: UNKNOWN -> BONDING_CURVE (0%, NOT filtered) -> 20% milestone -> GRADUATED -> PumpSwap."""
    mgr = LifecycleManager(LifecycleConfig())
    mint = make_pubkey("lifecycle-mint")
    creator = make_pubkey("lifecycle-creator")
    pool = make_pubkey("lifecycle-pumpswap-pool")
    t0 = datetime(2026, 12, 5, 5, 0, 0, tzinfo=UTC)

    # 1. Token creation observed from 0% curve progress
    tok, bc_mkt, create_evs = mgr.on_token_created(
        mint,
        ts_recv=t0,
        ts_chain=t0 - timedelta(seconds=1),
        slot=310_100_000,
        creator=creator,
        creation_signature=make_signature("lc-create"),
    )
    assert tok.current_market_state == MarketState.BONDING_CURVE
    assert tok.reached_20pct_curve is False
    assert bc_mkt.market_id == f"bc:{mint}"
    assert bc_mkt.market_type == MarketType.PUMP_BONDING_CURVE
    assert bc_mkt.status == "ACTIVE"
    assert len(create_evs) == 1
    assert create_evs[0].old_state == MarketState.UNKNOWN
    assert create_evs[0].new_state == MarketState.BONDING_CURVE

    # 2. Curve update at 10% progress (<20%): MUST be kept and NOT marked reached_20pct_curve
    rt_10pct = int(Decimal(INITIAL_REAL_TOKEN_RESERVES) * Decimal("0.90"))
    buf_10pct = build_bonding_curve_account(
        virtual_token_reserves=INITIAL_VIRTUAL_TOKEN_RESERVES - (INITIAL_REAL_TOKEN_RESERVES - rt_10pct),
        virtual_sol_reserves=INITIAL_VIRTUAL_SOL_RESERVES + 3_000_000_000,
        real_token_reserves=rt_10pct,
        real_sol_reserves=3_000_000_000,
        complete=False,
    )
    res_10 = ReserveReconstructor.from_bonding_curve_account(
        mint, buf_10pct, slot=310_100_010, ts_recv=t0 + timedelta(seconds=10)
    )
    assert res_10 is not None
    snap_10, dec_10 = res_10
    assert dec_10.bonding_curve_progress_pct == Decimal("10")
    evs_10 = mgr.on_bonding_curve_update(mint, snap_10, complete=dec_10.complete)
    assert evs_10 == []
    st_10 = mgr.get_state(mint)
    assert st_10 is not None
    assert st_10.token.current_market_state == MarketState.BONDING_CURVE
    assert st_10.token.reached_20pct_curve is False

    # 3. Curve update crossing 20% analytic milestone (25%)
    rt_25pct = int(Decimal(INITIAL_REAL_TOKEN_RESERVES) * Decimal("0.75"))
    buf_25pct = build_bonding_curve_account(
        virtual_token_reserves=INITIAL_VIRTUAL_TOKEN_RESERVES - (INITIAL_REAL_TOKEN_RESERVES - rt_25pct),
        virtual_sol_reserves=INITIAL_VIRTUAL_SOL_RESERVES + 9_000_000_000,
        real_token_reserves=rt_25pct,
        real_sol_reserves=9_000_000_000,
        complete=False,
    )
    res_25 = ReserveReconstructor.from_bonding_curve_account(
        mint, buf_25pct, slot=310_100_020, ts_recv=t0 + timedelta(seconds=20)
    )
    assert res_25 is not None
    snap_25, dec_25 = res_25
    evs_25 = mgr.on_bonding_curve_update(mint, snap_25, complete=dec_25.complete)
    assert len(evs_25) == 1
    assert evs_25[0].reason == "REACHED_20PCT_CURVE_MILESTONE"
    assert st_10.token.reached_20pct_curve is True

    # 4. Curve completion (complete=True) -> GRADUATED -> PumpSwap market opened separately
    buf_complete = build_bonding_curve_account(
        virtual_token_reserves=280_000_000 * 10**6,
        virtual_sol_reserves=115_000_000_000,
        real_token_reserves=0,
        real_sol_reserves=85_000_000_000,
        complete=True,
    )
    res_comp = ReserveReconstructor.from_bonding_curve_account(
        mint, buf_complete, slot=310_100_050, ts_recv=t0 + timedelta(seconds=50)
    )
    assert res_comp is not None
    snap_comp, dec_comp = res_comp
    assert dec_comp.complete is True
    assert dec_comp.bonding_curve_progress_pct == Decimal("100")

    mig_sig = make_signature("lc-migrate")
    evs_comp = mgr.on_bonding_curve_update(
        mint,
        snap_comp,
        complete=dec_comp.complete,
        pool_address=pool,
        migration_signature=mig_sig,
    )
    assert len(evs_comp) == 1
    assert evs_comp[0].old_state == MarketState.BONDING_CURVE
    assert evs_comp[0].new_state == MarketState.GRADUATED

    st = mgr.get_state(mint)
    assert st is not None
    assert st.token.current_market_state == MarketState.GRADUATED

    # Bonding Curve and PumpSwap MUST remain strictly distinct market instances
    assert set(st.markets.keys()) == {f"bc:{mint}", f"pumpswap:{pool}"}
    bc_inst = st.markets[f"bc:{mint}"]
    ps_inst = st.markets[f"pumpswap:{pool}"]
    assert bc_inst.market_id != ps_inst.market_id
    assert bc_inst.market_type == MarketType.PUMP_BONDING_CURVE
    assert ps_inst.market_type == MarketType.PUMPSWAP_AMM
    assert bc_inst.status == "MIGRATED"
    assert ps_inst.status == "ACTIVE"

    # 5. PumpSwap swap activity + per-tx PumpSwap reserve reconstruction (Trap 1A.7.4)
    ps_swap = SwapEventModel(
        signature=make_signature("ps-trade-1"),
        event_key=f"{make_signature('ps-trade-1')}:0:0:0",
        mint=mint,
        market_id=f"pumpswap:{pool}",
        market_type=MarketType.PUMPSWAP_AMM,
        pool_address=pool,
        program_id=PUMPSWAP_PROGRAM_ID,
        instruction_type="PUMPSWAP_BUY",
        side=SwapSide.BUY,
        quote_mint=WSOL_MINT,
        quote_amount_raw=500_000_000,
        quote_amount_ui=Decimal("0.5"),
        token_amount_raw=10_000_000_000,
        token_amount_ui=Decimal("10000"),
        price=Decimal("0.00005"),
        ts_recv=t0 + timedelta(seconds=60),
        decoder_version="2.1.0-stage0",
        ingest_mode=IngestMode.LIVE,
    )
    assert mgr.on_swap_activity(ps_swap) == []
    assert len(st.markets) == 2

    ps_anchor = DecodedAnchorEvent(
        program_id=PUMPSWAP_PROGRAM_ID,
        instruction_type="PUMPSWAP_SELL",
        venue="pump_amm",
        discriminator_hex="3e2f370aa503dc2a",
        pool=pool,
        side=SwapSide.SELL,
        pool_base_token_reserves=190_000_000_000_000,
        pool_quote_token_reserves=12_000_000_000,  # single-tx liquidity drain captured
    )
    pool_info = VerifiedPoolInfo(pool_address=pool, base_mint=mint, quote_mint=WSOL_MINT)
    ps_snap = ReserveReconstructor.from_pumpswap_event(
        ps_anchor, pool_info, slot=310_100_060, ts_recv=t0 + timedelta(seconds=61)
    )
    assert ps_snap is not None
    assert ps_snap.market_id == f"pumpswap:{pool}"
    assert ps_snap.market_type == MarketType.PUMPSWAP_AMM
    assert ps_snap.real_sol_reserves == 12_000_000_000

    # 6. Inactivity expiration -> INACTIVE
    expired = mgr.expire_inactive(now=t0 + timedelta(hours=3), inactivity_timeout_s=7200)
    assert len(expired) == 1
    assert expired[0].new_state == MarketState.INACTIVE
    assert st.token.current_market_state == MarketState.INACTIVE
    assert ps_inst.status == "INACTIVE"


def test_non_standard_curve_95_sol_at_9_6pct_and_void_pump_mint() -> None:
    """Non-standard curve ($PUMP & 95 SOL @ 9.6%) flagged is_non_standard_curve=True & progress=None."""
    # Case 1: 95 SOL real_sol_reserves at ~9.6% curve progress
    rt_9_6 = int(Decimal(INITIAL_REAL_TOKEN_RESERVES) * Decimal("0.904"))
    buf_ns = build_bonding_curve_account(
        virtual_token_reserves=INITIAL_VIRTUAL_TOKEN_RESERVES,
        virtual_sol_reserves=125 * 10**9,
        real_token_reserves=rt_9_6,
        real_sol_reserves=95 * 10**9,
        complete=False,
    )
    mint_ns = make_pubkey("ns-95sol-mint")
    decoded_ns = decode_bonding_curve_account(buf_ns, mint=mint_ns)
    assert decoded_ns is not None
    assert decoded_ns.is_non_standard_curve is True
    assert decoded_ns.bonding_curve_progress_pct is None
    assert decoded_ns.market_type == MarketType.PUMP_NON_STANDARD_CURVE
    assert decoded_ns.non_standard_reason == "real_sol_exceeds_90_while_progress_below_50pct"

    res = ReserveReconstructor.from_bonding_curve_account(
        mint_ns, buf_ns, ts_recv=datetime(2026, 12, 5, 5, 0, 0, tzinfo=UTC)
    )
    assert res is not None
    snap_ns, _ = res
    assert snap_ns.is_non_standard_curve is True
    assert snap_ns.bonding_curve_progress_pct is None
    assert snap_ns.market_type == MarketType.PUMP_NON_STANDARD_CURVE

    mgr = LifecycleManager()
    mgr.on_bonding_curve_update(mint_ns, snap_ns, complete=False)
    st = mgr.get_state(mint_ns)
    assert st is not None
    assert st.token.is_non_standard_curve is True

    # Case 2: $PUMP known void non-standard mint
    pump_token_mint = "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"
    buf_pump = build_bonding_curve_account(
        virtual_token_reserves=INITIAL_VIRTUAL_TOKEN_RESERVES,
        virtual_sol_reserves=INITIAL_VIRTUAL_SOL_RESERVES,
        real_token_reserves=INITIAL_REAL_TOKEN_RESERVES,
        real_sol_reserves=0,
        complete=False,
    )
    decoded_pump = decode_bonding_curve_account(buf_pump, mint=pump_token_mint)
    assert decoded_pump is not None
    assert decoded_pump.is_non_standard_curve is True
    assert decoded_pump.bonding_curve_progress_pct is None
    assert decoded_pump.market_type == MarketType.PUMP_NON_STANDARD_CURVE


def test_lifecycle_config_rejects_filtering_and_pda_is_off_curve() -> None:
    """observe_from_creation=False raises ValidationError; bonding curve PDA is off Ed25519 curve."""
    with pytest.raises(ValidationError, match="observe_from_creation"):
        LifecycleConfig(observe_from_creation=False)

    mint = make_pubkey("pda-test-mint")
    pda = derive_bonding_curve_pda(mint, PUMP_PROGRAM_ID)
    assert len(reg_b58decode(pda)) == 32
    assert is_on_ed25519_curve(reg_b58decode(pda)) is False
