"""Swap event normalizer implementing Section 1A.7 Traps 1, 2, and 3.

Trap 1: Multi-pool route (`Rings` foreign pool bug) — only bind PumpSwap events
        to `mint` when `VerifiedPoolRegistry` proves `pool.base_mint == mint`.
Trap 2: Non-WSOL `quote_mint` — fail closed (`price_in_sol=None`, `sol_equivalent_ui=None`)
        unless an explicit `quote_to_sol_rate` is provided.
Trap 3: Dual `trader` vs `trader_api` — match decoded vs API trades by
        `(signature, side, quote_amount_raw / base_amount_raw)` so relayer mismatches
        are quantified cleanly without polluting `trader`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from data.idl_registry import DECODER_VERSION, PUMPSWAP_POOL_MIN_LEN
from data.instruction_decoder import DecodedAnchorEvent
from data.models import (
    CanonicalEventKey,
    DataQualityEventModel,
    DataQualityFlag,
    IngestMode,
    MarketType,
    SwapEventModel,
)
from data.program_registry import (
    PUMP_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
    SOL_QUOTE_MINTS,
    USDC_MINT,
    WSOL_MINT,
    b58encode,
)
from data.transaction_decoder import DecodedTransactionResult


def _default_decimals_for_mint(mint: str) -> int:
    if mint in SOL_QUOTE_MINTS:
        return 9
    if mint == USDC_MINT:
        return 6
    return 6


@dataclass(frozen=True, slots=True)
class VerifiedPoolInfo:
    """Verified on-chain AMM pool metadata linking `pool_address` to `base_mint` & `quote_mint`."""

    pool_address: str
    base_mint: str
    quote_mint: str
    base_decimals: int = 6
    quote_decimals: int = 9
    lp_mint: str | None = None
    base_vault: str | None = None
    quote_vault: str | None = None
    creator: str | None = None
    market_type: MarketType = MarketType.PUMPSWAP_AMM
    source: str = "onchain_account"
    verified_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def decode_pumpswap_pool_account(
    data: bytes,
    pool_address: str,
    *,
    base_decimals: int = 6,
    quote_decimals: int | None = None,
    source: str = "pumpswap_pool_account",
) -> VerifiedPoolInfo | None:
    """Decode a PumpSwap Pool account (`len >= 203`, offset 11: 6 consecutive 32B pubkeys)."""
    if len(data) < PUMPSWAP_POOL_MIN_LEN:
        return None
    creator = b58encode(data[11:43])
    base_mint = b58encode(data[43:75])
    quote_mint = b58encode(data[75:107])
    lp_mint = b58encode(data[107:139])
    base_vault = b58encode(data[139:171])
    quote_vault = b58encode(data[171:203])
    q_dec = quote_decimals if quote_decimals is not None else _default_decimals_for_mint(quote_mint)
    return VerifiedPoolInfo(
        pool_address=pool_address,
        base_mint=base_mint,
        quote_mint=quote_mint,
        base_decimals=base_decimals,
        quote_decimals=q_dec,
        lp_mint=lp_mint,
        base_vault=base_vault,
        quote_vault=quote_vault,
        creator=creator,
        market_type=MarketType.PUMPSWAP_AMM,
        source=source,
    )


class VerifiedPoolRegistry:
    """Registry mapping verified `pool_address` -> `VerifiedPoolInfo`."""

    def __init__(self) -> None:
        self._pools: dict[str, VerifiedPoolInfo] = {}

    def register_pool(self, info: VerifiedPoolInfo) -> None:
        """Register or update a verified pool."""
        self._pools[info.pool_address] = info

    def register_from_account_data(
        self,
        pool_address: str,
        data: bytes,
        *,
        base_decimals: int = 6,
        quote_decimals: int | None = None,
    ) -> VerifiedPoolInfo | None:
        """Decode and register a PumpSwap pool account buffer."""
        info = decode_pumpswap_pool_account(
            data,
            pool_address,
            base_decimals=base_decimals,
            quote_decimals=quote_decimals,
        )
        if info is not None:
            self.register_pool(info)
        return info

    def get_pool(self, pool_address: str) -> VerifiedPoolInfo | None:
        """Return verified metadata for `pool_address`, or None if unverified."""
        return self._pools.get(pool_address)

    def verify_pool_for_mint(
        self,
        pool_address: str,
        target_mint: str,
    ) -> tuple[bool, VerifiedPoolInfo | None]:
        """Return `(True, info)` iff `pool_address` is verified and `info.base_mint == target_mint`."""
        info = self._pools.get(pool_address)
        if info is None:
            return False, None
        return info.base_mint == target_mint, info

    def list_pools_for_mint(self, mint: str) -> list[VerifiedPoolInfo]:
        """Return all verified pools whose `base_mint == mint`."""
        return [info for info in self._pools.values() if info.base_mint == mint]


@dataclass(slots=True)
class NormalizationResult:
    """Result of normalizing all swap events in a decoded transaction."""

    swaps: list[SwapEventModel]
    ignored_foreign_events: list[DecodedAnchorEvent]
    unverified_pool_events: list[DecodedAnchorEvent]
    data_quality_events: list[DataQualityEventModel]


@dataclass(frozen=True, slots=True)
class ApiTradeComparison:
    """Comparison between an on-chain decoded SwapEventModel and an API trade record (Trap 3)."""

    signature: str
    side_match: bool
    quote_raw_match: bool
    base_raw_match: bool
    ratio_diff_rel: Decimal | None
    matched_core: bool
    trader_match: bool
    relayer_mismatch: bool
    trader_onchain: str | None
    trader_api: str | None
    decoded_ratio: Decimal | None
    api_ratio: Decimal | None


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def compare_decoded_with_api_trade(
    decoded_swap: SwapEventModel,
    api_trade: Mapping[str, Any],
    *,
    ratio_tolerance_rel: Decimal = Decimal("0.05"),
) -> ApiTradeComparison:
    """Compare on-chain `SwapEventModel` against API trade using `(signature, side, quote/base)`.

    Wallet mismatches caused by aggregator/relayer routers (e.g. `HTVZVEQM...`) are
    reported in `relayer_mismatch=True` while `matched_core` remains True when signature,
    side, and raw quote/base amounts (or their ratio) agree.
    """
    api_sig = str(api_trade.get("txId") or api_trade.get("tx") or api_trade.get("signature") or "")
    api_side_raw = str(api_trade.get("side") or "").upper()
    side_match = api_sig == decoded_swap.signature and api_side_raw == decoded_swap.side.value

    base_amt_obj = api_trade.get("baseAmount")
    quote_amt_obj = api_trade.get("quoteAmount")
    api_base_raw = (
        _to_int(base_amt_obj.get("raw"))
        if isinstance(base_amt_obj, Mapping)
        else _to_int(api_trade.get("base"))
    )
    api_quote_raw = (
        _to_int(quote_amt_obj.get("raw"))
        if isinstance(quote_amt_obj, Mapping)
        else _to_int(api_trade.get("quote"))
    )

    quote_raw_match = api_quote_raw is not None and api_quote_raw == decoded_swap.quote_amount_raw
    base_raw_match = api_base_raw is not None and api_base_raw == decoded_swap.token_amount_raw

    decoded_ratio: Decimal | None = None
    if decoded_swap.token_amount_raw > 0:
        decoded_ratio = Decimal(decoded_swap.quote_amount_raw) / Decimal(decoded_swap.token_amount_raw)

    api_ratio: Decimal | None = None
    if api_base_raw is not None and api_base_raw > 0 and api_quote_raw is not None:
        api_ratio = Decimal(api_quote_raw) / Decimal(api_base_raw)

    ratio_diff_rel: Decimal | None = None
    ratio_close = False
    if decoded_ratio is not None and api_ratio is not None and api_ratio > 0:
        ratio_diff_rel = abs(decoded_ratio - api_ratio) / api_ratio
        ratio_close = ratio_diff_rel <= ratio_tolerance_rel

    trader_obj = api_trade.get("trader")
    api_trader = (
        str(trader_obj.get("address"))
        if isinstance(trader_obj, Mapping) and trader_obj.get("address")
        else (str(trader_obj) if isinstance(trader_obj, str) and trader_obj else None)
    )
    if api_trader is None and api_trade.get("trader_api"):
        api_trader = str(api_trade["trader_api"])

    trader_match = (
        decoded_swap.trader is not None and api_trader is not None and decoded_swap.trader == api_trader
    )
    matched_core = side_match and ((quote_raw_match and base_raw_match) or ratio_close)
    relayer_mismatch = matched_core and not trader_match

    return ApiTradeComparison(
        signature=decoded_swap.signature,
        side_match=side_match,
        quote_raw_match=quote_raw_match,
        base_raw_match=base_raw_match,
        ratio_diff_rel=ratio_diff_rel,
        matched_core=matched_core,
        trader_match=trader_match,
        relayer_mismatch=relayer_mismatch,
        trader_onchain=decoded_swap.trader,
        trader_api=api_trader,
        decoded_ratio=decoded_ratio,
        api_ratio=api_ratio,
    )


class SwapNormalizer:
    """Normalizes decoded Pump.fun and PumpSwap swap events into `SwapEventModel`s."""

    def __init__(self, pool_registry: VerifiedPoolRegistry | None = None) -> None:
        self.pool_registry = pool_registry or VerifiedPoolRegistry()

    def _compute_amounts_and_prices(
        self,
        *,
        quote_amount_raw: int,
        token_amount_raw: int,
        quote_mint: str,
        quote_decimals: int,
        token_decimals: int,
        quote_to_sol_rate: Decimal | None,
    ) -> tuple[Decimal, Decimal, Decimal, Decimal | None, Decimal | None, bool]:
        quote_amount_ui = Decimal(quote_amount_raw) / (Decimal(10) ** quote_decimals)
        token_amount_ui = Decimal(token_amount_raw) / (Decimal(10) ** token_decimals)
        price = (quote_amount_ui / token_amount_ui) if token_amount_ui > 0 else Decimal("0")

        if quote_mint in SOL_QUOTE_MINTS:
            return quote_amount_ui, token_amount_ui, price, quote_amount_ui, price, False

        # Trap 2: Non-WSOL quote_mint MUST NOT be treated as 1:1 SOL.
        if quote_to_sol_rate is not None and quote_to_sol_rate > 0:
            sol_equiv = quote_amount_ui * quote_to_sol_rate
            price_in_sol = price * quote_to_sol_rate
            return quote_amount_ui, token_amount_ui, price, sol_equiv, price_in_sol, True

        return quote_amount_ui, token_amount_ui, price, None, None, True

    def normalize_transaction(
        self,
        decoded_tx: DecodedTransactionResult,
        *,
        target_mint: str | None = None,
        quote_to_sol_rate: Decimal | None = None,
        quote_to_sol_rates: Mapping[str, Decimal] | None = None,
        trader_api: str | None = None,
        token_decimals_override: int | None = None,
    ) -> NormalizationResult:
        """Normalize swap events from `decoded_tx`, enforcing Traps 1, 2, and 3."""
        swaps: list[SwapEventModel] = []
        ignored_foreign: list[DecodedAnchorEvent] = []
        unverified_pools: list[DecodedAnchorEvent] = []
        dq_events: list[DataQualityEventModel] = []

        if decoded_tx.is_error:
            return NormalizationResult(
                swaps=[],
                ignored_foreign_events=[],
                unverified_pool_events=[],
                data_quality_events=[],
            )

        availability_ts = None if decoded_tx.ingest_mode == IngestMode.BACKFILL else decoded_tx.ts_recv

        for ev in decoded_tx.events:
            if ev.instruction_type not in ("PUMP_TRADE", "PUMPSWAP_BUY", "PUMPSWAP_SELL"):
                continue
            if ev.side is None or ev.token_amount_raw is None or ev.quote_amount_raw is None:
                continue

            if ev.instruction_type == "PUMP_TRADE":
                mint = ev.mint
                if not mint:
                    continue
                if target_mint is not None and mint != target_mint:
                    ignored_foreign.append(ev)
                    dq_events.append(
                        DataQualityEventModel(
                            event_type="FOREIGN_POOL_IGNORED",
                            severity="INFO",
                            provider=decoded_tx.provider,
                            mint=target_mint,
                            slot=decoded_tx.slot,
                            ts_recv=decoded_tx.ts_recv,
                            details={
                                "signature": decoded_tx.signature,
                                "actual_mint": mint,
                                "target_mint": target_mint,
                            },
                        )
                    )
                    continue

                tok_dec = (
                    token_decimals_override
                    if token_decimals_override is not None
                    else decoded_tx.token_decimals_by_mint.get(mint, 6)
                )
                q_ui, t_ui, px, sol_eq, px_sol, _ = self._compute_amounts_and_prices(
                    quote_amount_raw=ev.quote_amount_raw,
                    token_amount_raw=ev.token_amount_raw,
                    quote_mint=WSOL_MINT,
                    quote_decimals=9,
                    token_decimals=tok_dec,
                    quote_to_sol_rate=Decimal("1"),
                )
                quality = DataQualityFlag.SLOT_REORGED if decoded_tx.is_reorged else ev.data_quality
                if decoded_tx.log_truncated and quality == DataQualityFlag.CLEAN:
                    quality = DataQualityFlag.LOG_TRUNCATED
                elif decoded_tx.ingest_mode == IngestMode.MOCK and quality == DataQualityFlag.CLEAN:
                    quality = DataQualityFlag.MOCK_SYNTHETIC

                key = CanonicalEventKey.build(
                    signature=decoded_tx.signature,
                    instruction_index=ev.instruction_index,
                    inner_instruction_index=ev.inner_instruction_index,
                    event_index=ev.event_index,
                    first_seen_at=decoded_tx.ts_recv,
                    first_provider=decoded_tx.provider,
                )
                swaps.append(
                    SwapEventModel(
                        signature=decoded_tx.signature,
                        event_key=key.event_key,
                        mint=mint,
                        market_id=f"bc:{mint}",
                        market_type=MarketType.PUMP_BONDING_CURVE,
                        pool_address=f"bc:{mint}",
                        program_id=PUMP_PROGRAM_ID,
                        instruction_type=ev.instruction_type,
                        side=ev.side,
                        quote_mint=WSOL_MINT,
                        quote_decimals=9,
                        token_decimals=tok_dec,
                        quote_amount_raw=ev.quote_amount_raw,
                        quote_amount_ui=q_ui,
                        token_amount_raw=ev.token_amount_raw,
                        token_amount_ui=t_ui,
                        sol_equivalent_ui=sol_eq,
                        price=px,
                        price_in_sol=px_sol,
                        trader=ev.user,
                        trader_api=trader_api,
                        lp_fee_bps=None,
                        protocol_fee_bps=None,
                        ts_chain=ev.ts_chain if ev.ts_chain is not None else decoded_tx.ts_chain,
                        ts_recv=decoded_tx.ts_recv,
                        availability_ts=availability_ts,
                        slot=decoded_tx.slot,
                        decoder_version=DECODER_VERSION,
                        commitment=decoded_tx.commitment,
                        ingest_mode=decoded_tx.ingest_mode,
                        data_quality=quality,
                    )
                )
                continue

            # PumpSwap BuyEvent / SellEvent — Trap 1: MUST verify pool_address -> base_mint!
            pool_addr = ev.pool
            if not pool_addr:
                unverified_pools.append(ev)
                continue

            pool_info = self.pool_registry.get_pool(pool_addr)
            if pool_info is None:
                unverified_pools.append(ev)
                dq_events.append(
                    DataQualityEventModel(
                        event_type=DataQualityFlag.UNVERIFIED_POOL.value,
                        severity="WARN",
                        provider=decoded_tx.provider,
                        mint=target_mint,
                        slot=decoded_tx.slot,
                        ts_recv=decoded_tx.ts_recv,
                        details={
                            "signature": decoded_tx.signature,
                            "pool_address": pool_addr,
                            "instruction_type": ev.instruction_type,
                            "reason": "pool_base_mint_not_verified",
                        },
                    )
                )
                continue

            if target_mint is not None and pool_info.base_mint != target_mint:
                # Foreign pool in multi-pool route (e.g. SOL -> Coin X -> Coin Y) — NEVER bind to target_mint!
                ignored_foreign.append(ev)
                dq_events.append(
                    DataQualityEventModel(
                        event_type=DataQualityFlag.FOREIGN_POOL_IGNORED.value,
                        severity="INFO",
                        provider=decoded_tx.provider,
                        mint=target_mint,
                        slot=decoded_tx.slot,
                        ts_recv=decoded_tx.ts_recv,
                        details={
                            "signature": decoded_tx.signature,
                            "pool_address": pool_addr,
                            "pool_base_mint": pool_info.base_mint,
                            "target_mint": target_mint,
                        },
                    )
                )
                continue

            mint = pool_info.base_mint
            tok_dec = (
                token_decimals_override
                if token_decimals_override is not None
                else decoded_tx.token_decimals_by_mint.get(mint, pool_info.base_decimals)
            )
            q_dec = decoded_tx.token_decimals_by_mint.get(pool_info.quote_mint, pool_info.quote_decimals)
            rate = quote_to_sol_rate
            if rate is None and quote_to_sol_rates is not None:
                rate = quote_to_sol_rates.get(pool_info.quote_mint)

            q_ui, t_ui, px, sol_eq, px_sol, is_non_wsol = self._compute_amounts_and_prices(
                quote_amount_raw=ev.quote_amount_raw,
                token_amount_raw=ev.token_amount_raw,
                quote_mint=pool_info.quote_mint,
                quote_decimals=q_dec,
                token_decimals=tok_dec,
                quote_to_sol_rate=rate,
            )

            quality = ev.data_quality
            if decoded_tx.is_reorged:
                quality = DataQualityFlag.SLOT_REORGED
            elif is_non_wsol:
                quality = DataQualityFlag.NON_WSOL_QUOTE
            elif decoded_tx.log_truncated:
                quality = DataQualityFlag.LOG_TRUNCATED
            elif decoded_tx.ingest_mode == IngestMode.MOCK and quality == DataQualityFlag.CLEAN:
                quality = DataQualityFlag.MOCK_SYNTHETIC

            key = CanonicalEventKey.build(
                signature=decoded_tx.signature,
                instruction_index=ev.instruction_index,
                inner_instruction_index=ev.inner_instruction_index,
                event_index=ev.event_index,
                first_seen_at=decoded_tx.ts_recv,
                first_provider=decoded_tx.provider,
            )
            swaps.append(
                SwapEventModel(
                    signature=decoded_tx.signature,
                    event_key=key.event_key,
                    mint=mint,
                    market_id=f"pumpswap:{pool_addr}",
                    market_type=pool_info.market_type,
                    pool_address=pool_addr,
                    program_id=PUMPSWAP_PROGRAM_ID,
                    instruction_type=ev.instruction_type,
                    side=ev.side,
                    quote_mint=pool_info.quote_mint,
                    quote_decimals=q_dec,
                    token_decimals=tok_dec,
                    quote_amount_raw=ev.quote_amount_raw,
                    quote_amount_ui=q_ui,
                    token_amount_raw=ev.token_amount_raw,
                    token_amount_ui=t_ui,
                    sol_equivalent_ui=sol_eq,
                    price=px,
                    price_in_sol=px_sol,
                    trader=ev.user,
                    trader_api=trader_api,
                    lp_fee_bps=ev.lp_fee_bps,
                    protocol_fee_bps=ev.protocol_fee_bps,
                    ts_chain=ev.ts_chain if ev.ts_chain is not None else decoded_tx.ts_chain,
                    ts_recv=decoded_tx.ts_recv,
                    availability_ts=availability_ts,
                    slot=decoded_tx.slot,
                    decoder_version=DECODER_VERSION,
                    commitment=decoded_tx.commitment,
                    ingest_mode=decoded_tx.ingest_mode,
                    data_quality=quality,
                )
            )

        return NormalizationResult(
            swaps=swaps,
            ignored_foreign_events=ignored_foreign,
            unverified_pool_events=unverified_pools,
            data_quality_events=dq_events,
        )
