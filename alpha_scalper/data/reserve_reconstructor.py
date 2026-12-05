"""On-chain reserve reconstruction for Pump.fun Bonding Curves & PumpSwap AMM pools.

Implements:
- Exact `<QQQQQ` @8..48 + `complete = bool(buf[48])` Bonding Curve account decoding.
- Exact `Decimal` curve progress calculation (never from external API market cap).
- Non-standard curve detection (`$PUMP`, `real_token > INITIAL_REAL_TOKEN`,
  `real_sol > 90 SOL` at `<50%` progress, or virtual reserve invariant mismatch).
- Per-transaction PumpSwap reserve snapshots (`pool_base_token_reserves`,
  `pool_quote_token_reserves`) capturing single-tx liquidity drains/rugs (Trap 1A.7.4).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from data.idl_registry import DECODER_VERSION, PUMP_BONDING_CURVE_MIN_LEN
from data.instruction_decoder import DecodedAnchorEvent
from data.models import IngestMode, MarketType, ReserveSnapshotModel
from data.program_registry import (
    SOL_QUOTE_MINTS,
    VOID_NON_STANDARD_CURVE_MINTS,
    WSOL_MINT,
    derive_bonding_curve_pda,
)
from data.swap_normalizer import VerifiedPoolInfo

INITIAL_VIRTUAL_TOKEN_RESERVES = 1_073_000_000 * 10**6
INITIAL_VIRTUAL_SOL_RESERVES = 30 * 10**9
INITIAL_REAL_TOKEN_RESERVES = 793_100_000 * 10**6
NON_STANDARD_REAL_SOL_THRESHOLD = 90 * 10**9


@dataclass(frozen=True, slots=True)
class DecodedBondingCurve:
    """Raw decoded fields from a Pump.fun Bonding Curve account buffer."""

    virtual_token_reserves: int
    virtual_sol_reserves: int
    real_token_reserves: int
    real_sol_reserves: int
    token_total_supply: int
    complete: bool
    is_non_standard_curve: bool
    non_standard_reason: str | None
    bonding_curve_progress_pct: Decimal | None
    market_type: MarketType


def decode_bonding_curve_account(
    data: bytes,
    *,
    mint: str | None = None,
) -> DecodedBondingCurve | None:
    """Decode `<QQQQQ` at offsets 8..48 + `complete = bool(data[48])`."""
    if not data or len(data) < PUMP_BONDING_CURVE_MIN_LEN:
        return None
    vt, vs, rt, rs, supply = struct.unpack_from("<QQQQQ", data, 8)
    complete = bool(data[48])

    raw_progress = (Decimal(1) - (Decimal(rt) / Decimal(INITIAL_REAL_TOKEN_RESERVES))) * Decimal(100)
    clamped_progress = max(Decimal("0"), min(Decimal("100"), raw_progress))

    reason: str | None = None
    if mint is not None and mint in VOID_NON_STANDARD_CURVE_MINTS:
        reason = "known_void_non_standard_mint"
    elif rt > INITIAL_REAL_TOKEN_RESERVES:
        reason = "real_token_reserves_exceeds_initial"
    elif rs > NON_STANDARD_REAL_SOL_THRESHOLD and raw_progress < Decimal("50"):
        reason = "real_sol_exceeds_90_while_progress_below_50pct"
    elif rt > vt:
        reason = "virtual_token_below_real_token"
    elif rs > vs:
        reason = "virtual_sol_below_real_sol"
    elif vt > INITIAL_VIRTUAL_TOKEN_RESERVES:
        reason = "virtual_token_exceeds_initial_invariant"
    elif not complete and (vt == 0 or vs == 0):
        reason = "incomplete_curve_with_zero_virtual_reserves"
    elif not complete and vs < INITIAL_VIRTUAL_SOL_RESERVES:
        reason = "incomplete_curve_virtual_sol_below_30"

    is_non_standard = reason is not None
    return DecodedBondingCurve(
        virtual_token_reserves=int(vt),
        virtual_sol_reserves=int(vs),
        real_token_reserves=int(rt),
        real_sol_reserves=int(rs),
        token_total_supply=int(supply),
        complete=complete,
        is_non_standard_curve=is_non_standard,
        non_standard_reason=reason,
        bonding_curve_progress_pct=None if is_non_standard else clamped_progress,
        market_type=(
            MarketType.PUMP_NON_STANDARD_CURVE if is_non_standard else MarketType.PUMP_BONDING_CURVE
        ),
    )


def decode_spl_token_account_amount(data: bytes) -> int | None:
    """Decode raw SPL token account amount (`<Q` at offset 64, `len >= 72`)."""
    if not data or len(data) < 72:
        return None
    return int(struct.unpack_from("<Q", data, 64)[0])


class ReserveReconstructor:
    """Builds canonical `ReserveSnapshotModel` records from accounts and tx events."""

    @staticmethod
    def from_bonding_curve_account(
        mint: str,
        data: bytes,
        *,
        pool_address: str | None = None,
        slot: int | None = None,
        ts_chain: datetime | None = None,
        ts_recv: datetime | None = None,
        ingest_mode: IngestMode = IngestMode.LIVE,
    ) -> tuple[ReserveSnapshotModel, DecodedBondingCurve] | None:
        """Decode a Bonding Curve account into a `ReserveSnapshotModel` + decoded details."""
        decoded = decode_bonding_curve_account(data, mint=mint)
        if decoded is None:
            return None
        recv = ts_recv or datetime.now(UTC)
        curve_addr = pool_address or derive_bonding_curve_pda(mint)
        status = (
            f"NON_STANDARD_CURVE:{decoded.non_standard_reason}"
            if decoded.is_non_standard_curve
            else "VERIFIED_CURVE_ACCOUNT"
        )
        snapshot = ReserveSnapshotModel(
            market_id=f"bc:{mint}",
            market_type=decoded.market_type,
            mint=mint,
            pool_address=curve_addr,
            slot=slot,
            ts_chain=ts_chain,
            ts_recv=recv,
            quote_mint=WSOL_MINT,
            real_sol_reserves=decoded.real_sol_reserves,
            virtual_sol_reserves=decoded.virtual_sol_reserves,
            token_reserves=decoded.real_token_reserves,
            virtual_token_reserves=decoded.virtual_token_reserves,
            supply_raw=decoded.token_total_supply,
            bonding_curve_progress_pct=decoded.bonding_curve_progress_pct,
            is_non_standard_curve=decoded.is_non_standard_curve,
            snapshot_type="BONDING_CURVE_ACCOUNT",
            reconstruction_status=status,
            decoder_version=DECODER_VERSION,
            ingest_mode=ingest_mode,
        )
        return snapshot, decoded

    @staticmethod
    def from_pumpswap_event(
        event: DecodedAnchorEvent,
        pool_info: VerifiedPoolInfo,
        *,
        slot: int | None = None,
        ts_chain: datetime | None = None,
        ts_recv: datetime | None = None,
        ingest_mode: IngestMode = IngestMode.LIVE,
    ) -> ReserveSnapshotModel | None:
        """Reconstruct per-tx PumpSwap reserve snapshot from `BuyEvent` / `SellEvent` (Trap 1A.7.4)."""
        if event.pool_base_token_reserves is None or event.pool_quote_token_reserves is None:
            return None
        if pool_info.pool_address != event.pool:
            raise ValueError(
                f"Pool mismatch in reserve reconstruction: event.pool={event.pool} vs verified={pool_info.pool_address}"
            )
        recv = ts_recv or datetime.now(UTC)
        is_sol_quote = pool_info.quote_mint in SOL_QUOTE_MINTS
        real_sol = event.pool_quote_token_reserves if is_sol_quote else None
        status = "VERIFIED_TX_RESERVES" if is_sol_quote else "VERIFIED_TX_RESERVES_NON_WSOL_QUOTE"
        return ReserveSnapshotModel(
            market_id=f"pumpswap:{pool_info.pool_address}",
            market_type=pool_info.market_type,
            mint=pool_info.base_mint,
            pool_address=pool_info.pool_address,
            slot=slot,
            ts_chain=ts_chain if ts_chain is not None else event.ts_chain,
            ts_recv=recv,
            quote_mint=pool_info.quote_mint,
            real_sol_reserves=real_sol,
            virtual_sol_reserves=None,
            token_reserves=event.pool_base_token_reserves,
            virtual_token_reserves=None,
            supply_raw=None,
            bonding_curve_progress_pct=None,
            is_non_standard_curve=False,
            snapshot_type="PUMPSWAP_TX_EVENT",
            reconstruction_status=status,
            decoder_version=DECODER_VERSION,
            ingest_mode=ingest_mode,
        )

    @staticmethod
    def from_pumpswap_vaults(
        pool_info: VerifiedPoolInfo,
        *,
        base_vault_amount: int,
        quote_vault_amount: int,
        slot: int | None = None,
        ts_chain: datetime | None = None,
        ts_recv: datetime | None = None,
        ingest_mode: IngestMode = IngestMode.LIVE,
    ) -> ReserveSnapshotModel:
        """Reconstruct PumpSwap reserve snapshot from SPL vault account updates."""
        recv = ts_recv or datetime.now(UTC)
        is_sol_quote = pool_info.quote_mint in SOL_QUOTE_MINTS
        return ReserveSnapshotModel(
            market_id=f"pumpswap:{pool_info.pool_address}",
            market_type=pool_info.market_type,
            mint=pool_info.base_mint,
            pool_address=pool_info.pool_address,
            slot=slot,
            ts_chain=ts_chain,
            ts_recv=recv,
            quote_mint=pool_info.quote_mint,
            real_sol_reserves=quote_vault_amount if is_sol_quote else None,
            virtual_sol_reserves=None,
            token_reserves=base_vault_amount,
            virtual_token_reserves=None,
            supply_raw=None,
            bonding_curve_progress_pct=None,
            is_non_standard_curve=False,
            snapshot_type="PUMPSWAP_VAULT_ACCOUNTS",
            reconstruction_status="VERIFIED_VAULT_PAIR" if is_sol_quote else "VERIFIED_VAULT_PAIR_NON_WSOL",
            decoder_version=DECODER_VERSION,
            ingest_mode=ingest_mode,
        )
