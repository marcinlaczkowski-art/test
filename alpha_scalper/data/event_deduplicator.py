"""Raw vs canonical event deduplication and dual-trader reconciliation (Section 10)."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict

from data.models import (
    CanonicalEventKey,
    ChainEventModel,
    CommitmentLevel,
    DataQualityFlag,
    DedupConfidence,
    IngestMode,
    MarketType,
    RawEventModel,
    SwapEventModel,
    SwapSide,
    ensure_utc,
)

TradeFingerprint = tuple[str, str, int]


def _canonical_payload_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


class DeduplicationResult(BaseModel):
    """Output of ingesting one provider observation through `EventDeduplicator`."""

    model_config = ConfigDict(extra="forbid")

    raw_event: RawEventModel
    canonical_key: CanonicalEventKey
    chain_event: ChainEventModel
    is_duplicate: bool
    swap_event: SwapEventModel | None = None
    dual_trader_reconciled: bool = False


class EventDeduplicator:
    """Separates per-provider `RawEventModel` rows from canonical `ChainEventModel` / `SwapEventModel`."""

    def __init__(
        self,
        *,
        collector_instance_id: str = "alpha-collector-01",
        boot_id: str = "boot-0",
        decoder_version: str = "v2.1.0",
        max_cache_size: int = 100_000,
    ) -> None:
        if max_cache_size < 1:
            raise ValueError("max_cache_size must be >= 1")
        self.collector_instance_id = collector_instance_id
        self.boot_id = boot_id
        self.decoder_version = decoder_version
        self.max_cache_size = max_cache_size

        self._chain_by_key: OrderedDict[str, tuple[CanonicalEventKey, ChainEventModel]] = OrderedDict()
        self._swap_by_key: OrderedDict[str, SwapEventModel] = OrderedDict()
        self._key_by_trade_fp: OrderedDict[TradeFingerprint, str] = OrderedDict()

    def _remember_chain(self, event_key: str, key_obj: CanonicalEventKey, chain_ev: ChainEventModel) -> None:
        self._chain_by_key[event_key] = (key_obj, chain_ev)
        self._chain_by_key.move_to_end(event_key)
        while len(self._chain_by_key) > self.max_cache_size:
            evicted_key, _ = self._chain_by_key.popitem(last=False)
            self._swap_by_key.pop(evicted_key, None)

    def _remember_swap(
        self,
        event_key: str,
        swap: SwapEventModel,
        trade_fp: TradeFingerprint | None,
    ) -> None:
        self._swap_by_key[event_key] = swap
        self._swap_by_key.move_to_end(event_key)
        if trade_fp is not None:
            self._key_by_trade_fp[trade_fp] = event_key
            self._key_by_trade_fp.move_to_end(trade_fp)
            while len(self._key_by_trade_fp) > self.max_cache_size:
                self._key_by_trade_fp.popitem(last=False)

    @staticmethod
    def _build_canonical_key(
        *,
        signature: str,
        instruction_index: int | None,
        inner_instruction_index: int | None,
        event_index: int | None,
        first_seen_at: datetime,
        first_provider: str,
        payload_hash: str,
        api_surrogate_hint: str | None = None,
    ) -> CanonicalEventKey:
        if (
            (
                instruction_index is not None
                and inner_instruction_index is not None
                and event_index is not None
            )
            or event_index is not None
            or api_surrogate_hint
        ):
            return CanonicalEventKey.build(
                signature=signature,
                instruction_index=instruction_index,
                inner_instruction_index=inner_instruction_index,
                event_index=event_index,
                first_seen_at=first_seen_at,
                first_provider=first_provider,
                surrogate_hint=api_surrogate_hint,
            )
        return CanonicalEventKey(
            event_key=f"{signature}:hash:{payload_hash[:20]}",
            signature=signature,
            instruction_index=None,
            inner_instruction_index=None,
            event_index=None,
            first_seen_at=first_seen_at,
            first_provider=first_provider,
            dedup_confidence=DedupConfidence.PAYLOAD_HASH_SURROGATE,
        )

    @staticmethod
    def _build_api_surrogate_hint(
        *,
        api_event_index: int | None,
        side: SwapSide | str | None,
        quote_amount_raw: int | None,
    ) -> str | None:
        parts: list[str] = []
        if api_event_index is not None:
            parts.append(f"ev={api_event_index}")
        if side is not None and quote_amount_raw is not None:
            side_str = side.value if isinstance(side, SwapSide) else str(side).upper()
            parts.append(f"side={side_str}:q={int(quote_amount_raw)}")
        if not parts:
            return None
        return "|".join(parts)

    def ingest(
        self,
        *,
        provider: str,
        signature: str,
        event_type: str,
        payload: dict[str, Any],
        ts_recv: datetime | None = None,
        ts_published: datetime | None = None,
        ts_chain: datetime | None = None,
        slot: int | None = None,
        tx_index: int | None = None,
        instruction_index: int | None = None,
        inner_instruction_index: int | None = None,
        event_index: int | None = None,
        program_id: str = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
        provider_message_id: str | None = None,
        commitment: CommitmentLevel = CommitmentLevel.CONFIRMED,
        ingest_mode: IngestMode = IngestMode.LIVE,
        data_quality: DataQualityFlag = DataQualityFlag.CLEAN,
        availability_ts: datetime | None = None,
        process_monotonic_ns: int = 0,
        api_event_index: int | None = None,
        # Optional swap attributes for canonical swap deduplication & dual-trader reconciliation:
        mint: str | None = None,
        market_id: str | None = None,
        market_type: MarketType | None = None,
        pool_address: str | None = None,
        instruction_type: str | None = None,
        side: SwapSide | str | None = None,
        quote_mint: str | None = None,
        quote_decimals: int = 9,
        token_decimals: int = 6,
        quote_amount_raw: int | None = None,
        quote_amount_ui: Decimal | None = None,
        token_amount_raw: int | None = None,
        token_amount_ui: Decimal | None = None,
        price: Decimal | None = None,
        sol_equivalent_ui: Decimal | None = None,
        price_in_sol: Decimal | None = None,
        trader: str | None = None,
        trader_api: str | None = None,
        lp_fee_bps: int | None = None,
        protocol_fee_bps: int | None = None,
        decoder_version: str | None = None,
    ) -> DeduplicationResult:
        """Record `RawEventModel` and deduplicate into canonical `ChainEventModel` / `SwapEventModel`."""
        recv_utc = ensure_utc(ts_recv) if ts_recv is not None else datetime.now(UTC)
        assert recv_utc is not None
        pub_utc = ensure_utc(ts_published)
        chain_utc = ensure_utc(ts_chain)

        if ingest_mode == IngestMode.BACKFILL:
            if availability_ts is not None:
                raise ValueError("BACKFILL events must have availability_ts=None.")
            resolved_avail = None
        elif ingest_mode == IngestMode.LIVE:
            resolved_avail = ensure_utc(availability_ts) if availability_ts is not None else recv_utc
        else:
            resolved_avail = ensure_utc(availability_ts)

        dec_ver = decoder_version or self.decoder_version
        payload_copy = dict(payload)
        payload_hash = _canonical_payload_hash(payload_copy)
        raw_id = f"raw-{uuid.uuid4().hex}"

        raw_event = RawEventModel(
            id=raw_id,
            provider=provider,
            provider_message_id=provider_message_id,
            event_type=event_type,
            payload=payload_copy,
            payload_hash=payload_hash,
            ts_recv=recv_utc,
            ts_published=pub_utc,
            slot=slot,
            signature=signature,
            commitment=commitment,
            ingest_mode=ingest_mode,
            collector_instance_id=self.collector_instance_id,
            decoder_version=dec_ver,
            created_at=recv_utc,
        )

        api_hint = self._build_api_surrogate_hint(
            api_event_index=api_event_index,
            side=side,
            quote_amount_raw=quote_amount_raw,
        )
        candidate_key = self._build_canonical_key(
            signature=signature,
            instruction_index=instruction_index,
            inner_instruction_index=inner_instruction_index,
            event_index=event_index,
            first_seen_at=recv_utc,
            first_provider=provider,
            payload_hash=payload_hash,
            api_surrogate_hint=api_hint,
        )

        trade_fp: TradeFingerprint | None = None
        if side is not None and quote_amount_raw is not None:
            side_norm = side.value if isinstance(side, SwapSide) else str(side).upper()
            trade_fp = (signature, side_norm, int(quote_amount_raw))

        matched_key_str: str | None = None
        if candidate_key.event_key in self._chain_by_key:
            matched_key_str = candidate_key.event_key
        elif trade_fp is not None and trade_fp in self._key_by_trade_fp:
            matched_key_str = self._key_by_trade_fp[trade_fp]

        if matched_key_str is not None and matched_key_str in self._chain_by_key:
            existing_key, existing_chain = self._chain_by_key[matched_key_str]
            self._chain_by_key.move_to_end(matched_key_str)
            # Upgrade missing provenance fields on the canonical ChainEventModel if newly observed.
            if existing_chain.slot is None and slot is not None:
                existing_chain.slot = slot
            if existing_chain.tx_index is None and tx_index is not None:
                existing_chain.tx_index = tx_index
            if existing_chain.ts_chain is None and chain_utc is not None:
                existing_chain.ts_chain = chain_utc

            existing_swap = self._swap_by_key.get(matched_key_str)
            reconciled = False
            if existing_swap is not None:
                if trader is not None and existing_swap.trader is None:
                    existing_swap.trader = trader
                    reconciled = True
                if trader_api is not None and existing_swap.trader_api is None:
                    existing_swap.trader_api = trader_api
                    reconciled = True
                if existing_swap.slot is None and slot is not None:
                    existing_swap.slot = slot
                if existing_swap.ts_chain is None and chain_utc is not None:
                    existing_swap.ts_chain = chain_utc
                if existing_swap.trader is not None and existing_swap.trader_api is not None:
                    reconciled = True
                # Index the new exact key as well if it arrived after a surrogate key.
                if candidate_key.event_key != matched_key_str:
                    self._chain_by_key[candidate_key.event_key] = (existing_key, existing_chain)
                    self._swap_by_key[candidate_key.event_key] = existing_swap

            return DeduplicationResult(
                raw_event=raw_event,
                canonical_key=existing_key,
                chain_event=existing_chain,
                is_duplicate=True,
                swap_event=existing_swap,
                dual_trader_reconciled=reconciled,
            )

        chain_event = ChainEventModel(
            event_key=candidate_key.event_key,
            signature=signature,
            slot=slot,
            tx_index=tx_index,
            instruction_index=instruction_index,
            inner_instruction_index=inner_instruction_index,
            event_index=event_index,
            program_id=program_id,
            event_type=event_type,
            ts_chain=chain_utc,
            ts_recv=recv_utc,
            commitment=commitment,
            ingest_mode=ingest_mode,
            data_quality=data_quality,
            availability_ts=resolved_avail,
            process_monotonic_ns=process_monotonic_ns,
            collector_instance_id=self.collector_instance_id,
            boot_id=self.boot_id,
            raw_payload_reference=raw_id,
        )
        self._remember_chain(candidate_key.event_key, candidate_key, chain_event)

        swap_event: SwapEventModel | None = None
        if (
            mint is not None
            and market_id is not None
            and market_type is not None
            and pool_address is not None
            and side is not None
            and quote_mint is not None
            and quote_amount_raw is not None
            and token_amount_raw is not None
            and price is not None
        ):
            side_enum = side if isinstance(side, SwapSide) else SwapSide(str(side).upper())
            q_ui = (
                quote_amount_ui
                if quote_amount_ui is not None
                else Decimal(quote_amount_raw) / (Decimal(10) ** quote_decimals)
            )
            t_ui = (
                token_amount_ui
                if token_amount_ui is not None
                else Decimal(token_amount_raw) / (Decimal(10) ** token_decimals)
            )
            swap_event = SwapEventModel(
                signature=signature,
                event_key=candidate_key.event_key,
                mint=mint,
                market_id=market_id,
                market_type=market_type,
                pool_address=pool_address,
                program_id=program_id,
                instruction_type=instruction_type or event_type,
                side=side_enum,
                quote_mint=quote_mint,
                quote_decimals=quote_decimals,
                token_decimals=token_decimals,
                quote_amount_raw=quote_amount_raw,
                quote_amount_ui=q_ui,
                token_amount_raw=token_amount_raw,
                token_amount_ui=t_ui,
                sol_equivalent_ui=sol_equivalent_ui,
                price=price,
                price_in_sol=price_in_sol,
                trader=trader,
                trader_api=trader_api,
                lp_fee_bps=lp_fee_bps,
                protocol_fee_bps=protocol_fee_bps,
                ts_chain=chain_utc,
                ts_recv=recv_utc,
                availability_ts=resolved_avail,
                slot=slot,
                decoder_version=dec_ver,
                commitment=commitment,
                ingest_mode=ingest_mode,
                data_quality=data_quality,
            )
            self._remember_swap(candidate_key.event_key, swap_event, trade_fp)

        return DeduplicationResult(
            raw_event=raw_event,
            canonical_key=candidate_key,
            chain_event=chain_event,
            is_duplicate=False,
            swap_event=swap_event,
            dual_trader_reconciled=bool(
                swap_event is not None
                and swap_event.trader is not None
                and swap_event.trader_api is not None
            ),
        )

    def ingest_swap_pair_check(self, event_key: str) -> SwapEventModel | None:
        """Return canonical `SwapEventModel` currently tracked for `event_key`, if any."""
        return self._swap_by_key.get(event_key)

    def canonical_event_count(self) -> int:
        return len({ce.event_key for _, ce in self._chain_by_key.values()})

    def canonical_swap_count(self) -> int:
        return len({sw.event_key for sw in self._swap_by_key.values()})
