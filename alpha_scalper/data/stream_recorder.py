"""High-level stream recorder orchestrator for ALPHA SCALPER V2.1 — Stage 0.

Wires together live/mock adapters (`HeliusWebSocketAdapter`,
`HeliusLaserStreamAdapter`, `PumpPortalAdapter`), reliability components
(`DurableEventBuffer`, `EventDeduplicator`, `CheckpointManager`, `RecoveryManager`),
decoders (`TransactionDecoder`, `SwapNormalizer`, `ReserveReconstructor`),
`LifecycleManager`, and storage sinks.
"""

from __future__ import annotations

import asyncio
import importlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol

from config.settings import Settings, get_settings, mask_sensitive_text
from data.helius_laserstream_adapter import HeliusLaserStreamAdapter
from data.helius_websocket_adapter import HeliusWebSocketAdapter
from data.lifecycle_manager import LifecycleManager
from data.models import (
    CanonicalEventKey,
    ChainEventModel,
    CollectorSessionModel,
    DataQualityEventModel,
    IngestMode,
    MarketInstanceModel,
    MarketLifecycleEventModel,
    MarketType,
    RawEventModel,
    ReserveSnapshotModel,
    SwapEventModel,
    TokenModel,
)
from data.program_registry import WSOL_MINT
from data.pumpportal_adapter import PumpPortalAdapter, PumpPortalSignal
from data.reserve_reconstructor import ReserveReconstructor
from data.rpc_backfill import RpcBackfill
from data.swap_normalizer import SwapNormalizer, VerifiedPoolInfo
from data.transaction_decoder import DecodedTransactionResult, TransactionDecoder


class RecorderStorageSink(Protocol):
    """Optional persistence interface for decoded Stage 0 entities."""

    async def persist_batch(self, result: ProcessedMessageResult) -> None: ...


@dataclass(slots=True)
class InMemoryRecorderStore:
    """Default in-memory sink collecting all persisted entities for inspection/tests."""

    raw_events: list[RawEventModel] = field(default_factory=list)
    chain_events: list[ChainEventModel] = field(default_factory=list)
    swaps: list[SwapEventModel] = field(default_factory=list)
    reserve_snapshots: list[ReserveSnapshotModel] = field(default_factory=list)
    tokens: dict[str, TokenModel] = field(default_factory=dict)
    markets: dict[str, MarketInstanceModel] = field(default_factory=dict)
    lifecycle_events: list[MarketLifecycleEventModel] = field(default_factory=list)
    data_quality_events: list[DataQualityEventModel] = field(default_factory=list)

    async def persist_batch(self, result: ProcessedMessageResult) -> None:
        if result.raw_event is not None:
            self.raw_events.append(result.raw_event)
        self.chain_events.extend(result.chain_events)
        self.swaps.extend(result.swaps)
        self.reserve_snapshots.extend(result.reserve_snapshots)
        for tok in result.tokens:
            self.tokens[tok.mint] = tok
        for mkt in result.markets:
            self.markets[mkt.market_id] = mkt
        self.lifecycle_events.extend(result.lifecycle_events)
        self.data_quality_events.extend(result.data_quality_events)


@dataclass(slots=True)
class ProcessedMessageResult:
    """Output of processing a single raw message or PumpPortal signal."""

    raw_event: RawEventModel | None = None
    decoded_tx: DecodedTransactionResult | None = None
    chain_events: list[ChainEventModel] = field(default_factory=list)
    swaps: list[SwapEventModel] = field(default_factory=list)
    reserve_snapshots: list[ReserveSnapshotModel] = field(default_factory=list)
    tokens: list[TokenModel] = field(default_factory=list)
    markets: list[MarketInstanceModel] = field(default_factory=list)
    lifecycle_events: list[MarketLifecycleEventModel] = field(default_factory=list)
    data_quality_events: list[DataQualityEventModel] = field(default_factory=list)
    deduplicated_skipped: int = 0


@dataclass(slots=True)
class RecorderSessionSummary:
    """Summary returned by `run_mock_session` / `run_live_session`."""

    session: CollectorSessionModel
    raw_events_processed: int = 0
    chain_events_emitted: int = 0
    swaps_emitted: int = 0
    reserve_snapshots_emitted: int = 0
    lifecycle_events_emitted: int = 0
    data_quality_events_emitted: int = 0
    deduplicated_skipped: int = 0
    errors: list[str] = field(default_factory=list)


def _try_instantiate(module_path: str, class_name: str, *args: Any, **kwargs: Any) -> Any | None:
    try:
        mod = importlib.import_module(module_path)
    except ImportError:
        return None
    cls = getattr(mod, class_name, None)
    if cls is None:
        return None
    try:
        return cls(*args, **kwargs)
    except Exception:
        return None


class StreamRecorder:
    """Coordinates live/mock stream ingestion, decoding, normalization, and lifecycle state."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        helius_ws: HeliusWebSocketAdapter | None = None,
        helius_laserstream: HeliusLaserStreamAdapter | None = None,
        pumpportal: PumpPortalAdapter | None = None,
        rpc_backfill: RpcBackfill | None = None,
        transaction_decoder: TransactionDecoder | None = None,
        swap_normalizer: SwapNormalizer | None = None,
        reserve_reconstructor: ReserveReconstructor | None = None,
        lifecycle_manager: LifecycleManager | None = None,
        durable_buffer: Any | None = None,
        deduplicator: Any | None = None,
        checkpoint_manager: Any | None = None,
        recovery_manager: Any | None = None,
        storage_sink: RecorderStorageSink | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        is_mock = self.settings.COLLECTOR_CONFIG.mode == "MOCK"

        self.helius_ws = helius_ws or HeliusWebSocketAdapter(
            self.settings.HELIUS_CONFIG,
            self.settings.COLLECTOR_CONFIG,
            mock_mode=is_mock,
        )
        self.helius_laserstream = helius_laserstream or HeliusLaserStreamAdapter(
            self.settings.HELIUS_CONFIG,
            mock_mode=is_mock,
            collector_instance_id=self.settings.COLLECTOR_CONFIG.instance_id,
        )
        self.pumpportal = pumpportal or PumpPortalAdapter(
            self.settings.PUMPPORTAL_CONFIG,
            self.settings.COLLECTOR_CONFIG,
            mock_mode=is_mock,
        )
        self.rpc_backfill = rpc_backfill or RpcBackfill(
            self.settings.HELIUS_CONFIG,
            self.settings.SOLANA_RPC_CONFIG,
            collector_instance_id=self.settings.COLLECTOR_CONFIG.instance_id,
        )

        self.transaction_decoder = transaction_decoder or TransactionDecoder(
            collector_instance_id=self.settings.COLLECTOR_CONFIG.instance_id,
        )
        self.swap_normalizer = swap_normalizer or SwapNormalizer()
        self.reserve_reconstructor = reserve_reconstructor or ReserveReconstructor()
        self.lifecycle_manager = lifecycle_manager or LifecycleManager(self.settings.LIFECYCLE_CONFIG)

        self.durable_buffer = durable_buffer or _try_instantiate(
            "data.durable_event_buffer",
            "DurableEventBuffer",
            self.settings.BUFFER_CONFIG,
        )
        self.deduplicator = deduplicator or _try_instantiate(
            "data.event_deduplicator",
            "EventDeduplicator",
        )
        self.checkpoint_manager = checkpoint_manager or _try_instantiate(
            "data.checkpoint_manager",
            "CheckpointManager",
            self.settings.BUFFER_CONFIG.spool_dir / "checkpoints.json",
        )
        self.recovery_manager = recovery_manager or _try_instantiate(
            "infrastructure.recovery_manager",
            "RecoveryManager",
        )
        self.storage_sink: RecorderStorageSink = storage_sink or InMemoryRecorderStore()

        self._seen_keys_fallback: set[str] = set()
        self._stop_requested = False
        self._last_slot: int | None = None

    def _is_duplicate_chain_event(
        self,
        raw_event: RawEventModel,
        chain_ev: ChainEventModel,
    ) -> bool:
        if self.deduplicator is not None:
            ingest_fn = getattr(self.deduplicator, "ingest", None)
            if callable(ingest_fn):
                res = ingest_fn(
                    provider=raw_event.provider,
                    signature=chain_ev.signature,
                    event_type=chain_ev.event_type,
                    payload=raw_event.payload,
                    ts_recv=chain_ev.ts_recv,
                    ts_published=raw_event.ts_published,
                    ts_chain=chain_ev.ts_chain,
                    slot=chain_ev.slot,
                    tx_index=chain_ev.tx_index,
                    instruction_index=chain_ev.instruction_index,
                    inner_instruction_index=chain_ev.inner_instruction_index,
                    event_index=chain_ev.event_index,
                    program_id=chain_ev.program_id,
                    provider_message_id=raw_event.provider_message_id,
                    commitment=chain_ev.commitment,
                    ingest_mode=chain_ev.ingest_mode,
                    data_quality=chain_ev.data_quality,
                    availability_ts=chain_ev.availability_ts,
                    process_monotonic_ns=chain_ev.process_monotonic_ns,
                )
                return bool(getattr(res, "is_duplicate", False))
            for method_name in ("is_duplicate_and_mark", "check_and_mark", "check_and_add"):
                fn = getattr(self.deduplicator, method_name, None)
                if callable(fn):
                    return bool(fn(chain_ev.event_key))

        if chain_ev.event_key in self._seen_keys_fallback:
            return True
        self._seen_keys_fallback.add(chain_ev.event_key)
        if len(self._seen_keys_fallback) > 200_000:
            self._seen_keys_fallback = set(list(self._seen_keys_fallback)[-100_000:])
        return False

    def _spool_raw_event(self, raw_event: RawEventModel) -> None:
        if self.durable_buffer is None:
            return
        append_fn = getattr(self.durable_buffer, "append", None)
        if callable(append_fn):
            append_fn(raw_event.event_type, raw_event, event_id=raw_event.id)
            return
        for method_name in ("write", "put"):
            fn = getattr(self.durable_buffer, method_name, None)
            if callable(fn):
                fn(raw_event)
                return

    def _update_checkpoint(self, raw_event: RawEventModel) -> None:
        if raw_event.slot is not None:
            self._last_slot = raw_event.slot
        if self.checkpoint_manager is None:
            return
        obs_fn = getattr(self.checkpoint_manager, "observe_slot", None)
        if callable(obs_fn) and raw_event.slot is not None:
            obs_fn(
                raw_event.provider,
                raw_event.slot,
                signature=raw_event.signature,
                ts_recv=raw_event.ts_recv,
                continuous_stream=(raw_event.ingest_mode != IngestMode.MOCK),
            )
            return
        for method_name in ("update", "record", "save_checkpoint"):
            fn = getattr(self.checkpoint_manager, method_name, None)
            if callable(fn):
                try:
                    fn(
                        provider=raw_event.provider,
                        slot=raw_event.slot,
                        signature=raw_event.signature,
                        event_ts=raw_event.ts_recv,
                    )
                except TypeError:
                    pass
                return

    def _maybe_register_mock_pool(self, raw_event: RawEventModel) -> None:
        """If raw event carries synthetic mock pool metadata, register it in VerifiedPoolRegistry."""
        payload = raw_event.payload
        if payload.get("synthetic") and payload.get("mock_mint") and payload.get("mock_pool"):
            pool_addr = str(payload["mock_pool"])
            if self.swap_normalizer.pool_registry.get_pool(pool_addr) is None:
                self.swap_normalizer.pool_registry.register_pool(
                    VerifiedPoolInfo(
                        pool_address=pool_addr,
                        base_mint=str(payload["mock_mint"]),
                        quote_mint=WSOL_MINT,
                        base_decimals=6,
                        quote_decimals=9,
                        market_type=MarketType.PUMPSWAP_AMM,
                        source="mock_synthetic",
                    )
                )

    def process_raw_message(
        self,
        raw_event: RawEventModel,
        *,
        target_mint: str | None = None,
        quote_to_sol_rates: dict[str, Decimal] | None = None,
    ) -> ProcessedMessageResult:
        """Decode, deduplicate, normalize, and update lifecycle state for one `RawEventModel`."""
        self._spool_raw_event(raw_event)
        self._maybe_register_mock_pool(raw_event)

        decoded = self.transaction_decoder.decode_raw_event(raw_event)
        dedup_skipped = 0
        kept_chain_events: list[ChainEventModel] = []
        kept_anchor_events = []

        for anchor_ev, chain_ev in zip(decoded.events, decoded.chain_events, strict=False):
            if self._is_duplicate_chain_event(raw_event, chain_ev):
                dedup_skipped += 1
                continue
            kept_chain_events.append(chain_ev)
            kept_anchor_events.append(anchor_ev)

        decoded.events = kept_anchor_events
        decoded.chain_events = kept_chain_events

        norm = self.swap_normalizer.normalize_transaction(
            decoded,
            target_mint=target_mint,
            quote_to_sol_rates=quote_to_sol_rates,
        )

        snapshots: list[ReserveSnapshotModel] = []
        lifecycle_events: list[MarketLifecycleEventModel] = []
        touched_tokens: dict[str, TokenModel] = {}
        touched_markets: dict[str, MarketInstanceModel] = {}

        first_mint_in_tx = next((e.mint for e in decoded.events if e.mint), None)
        for ev in decoded.events:
            if ev.instruction_type in ("PUMP_CREATE", "PUMP_CREATE_V2"):
                create_mint = ev.mint or first_mint_in_tx
                if create_mint:
                    tok, mkt, lc_evs = self.lifecycle_manager.on_token_created(
                        create_mint,
                        ts_recv=decoded.ts_recv,
                        ts_chain=decoded.ts_chain,
                        slot=decoded.slot,
                        creation_signature=decoded.signature,
                        ingest_mode=decoded.ingest_mode,
                    )
                    touched_tokens[tok.mint] = tok
                    touched_markets[mkt.market_id] = mkt
                    lifecycle_events.extend(lc_evs)
            elif ev.instruction_type in ("PUMPSWAP_BUY", "PUMPSWAP_SELL") and ev.pool:
                pool_info = self.swap_normalizer.pool_registry.get_pool(ev.pool)
                if pool_info is not None:
                    snap = self.reserve_reconstructor.from_pumpswap_event(
                        ev,
                        pool_info,
                        slot=decoded.slot,
                        ts_chain=ev.ts_chain or decoded.ts_chain,
                        ts_recv=decoded.ts_recv,
                        ingest_mode=decoded.ingest_mode,
                    )
                    if snap is not None:
                        snapshots.append(snap)

        for swap in norm.swaps:
            lc_evs = self.lifecycle_manager.on_swap_activity(swap)
            lifecycle_events.extend(lc_evs)
            st = self.lifecycle_manager.get_state(swap.mint)
            if st is not None:
                touched_tokens[st.token.mint] = st.token
                for mkt_id, mkt in st.markets.items():
                    touched_markets[mkt_id] = mkt

        self._update_checkpoint(raw_event)
        dq_events = list(decoded.data_quality_events) + list(norm.data_quality_events)

        return ProcessedMessageResult(
            raw_event=raw_event,
            decoded_tx=decoded,
            chain_events=kept_chain_events,
            swaps=norm.swaps,
            reserve_snapshots=snapshots,
            tokens=list(touched_tokens.values()),
            markets=list(touched_markets.values()),
            lifecycle_events=lifecycle_events,
            data_quality_events=dq_events,
            deduplicated_skipped=dedup_skipped,
        )

    def process_pumpportal_signal(self, signal: PumpPortalSignal) -> ProcessedMessageResult:
        """Process a PumpPortal create or migration signal through lifecycle state."""
        self._spool_raw_event(signal.raw_event)
        dedup_key = CanonicalEventKey.build(
            signature=signal.signature or signal.raw_event.id,
            instruction_index=None,
            inner_instruction_index=None,
            event_index=0,
            first_seen_at=signal.ts_recv,
            first_provider=self.pumpportal.PROVIDER_NAME,
        ).event_key

        pp_chain_ev = ChainEventModel(
            event_key=dedup_key,
            signature=signal.signature or signal.raw_event.id,
            slot=signal.raw_event.slot,
            instruction_index=None,
            inner_instruction_index=None,
            event_index=0,
            program_id=self.pumpportal.PROVIDER_NAME,
            event_type=f"pumpportal_{signal.signal_type}",
            ts_chain=None,
            ts_recv=signal.ts_recv,
            commitment=signal.raw_event.commitment,
            ingest_mode=signal.raw_event.ingest_mode,
            availability_ts=None if signal.raw_event.ingest_mode == IngestMode.BACKFILL else signal.ts_recv,
            raw_payload_reference=signal.raw_event.id,
        )

        if self._is_duplicate_chain_event(signal.raw_event, pp_chain_ev):
            return ProcessedMessageResult(
                raw_event=signal.raw_event,
                deduplicated_skipped=1,
            )

        tokens: list[TokenModel] = []
        markets: list[MarketInstanceModel] = []
        lc_events: list[MarketLifecycleEventModel] = []

        if signal.signal_type == "new_token" and signal.mint:
            tok, mkt, evs = self.lifecycle_manager.on_token_created(
                signal.mint,
                ts_recv=signal.ts_recv,
                creator=signal.creator,
                creation_signature=signal.signature,
                name=signal.name,
                symbol=signal.symbol,
                ingest_mode=signal.raw_event.ingest_mode,
            )
            tokens.append(tok)
            markets.append(mkt)
            lc_events.extend(evs)
        elif signal.signal_type == "migration" and signal.mint:
            tok, mkt_opt, mig_ev = self.lifecycle_manager.on_migration(
                signal.mint,
                pool_address=signal.pool_address,
                ts_recv=signal.ts_recv,
                migration_signature=signal.signature,
                ingest_mode=signal.raw_event.ingest_mode,
            )
            tokens.append(tok)
            if mkt_opt is not None:
                markets.append(mkt_opt)
            lc_events.append(mig_ev)

        self._update_checkpoint(signal.raw_event)
        return ProcessedMessageResult(
            raw_event=signal.raw_event,
            tokens=tokens,
            markets=markets,
            lifecycle_events=lc_events,
        )

    async def _persist(self, res: ProcessedMessageResult, summary: RecorderSessionSummary) -> None:
        await self.storage_sink.persist_batch(res)
        summary.raw_events_processed += 1 if res.raw_event is not None else 0
        summary.chain_events_emitted += len(res.chain_events)
        summary.swaps_emitted += len(res.swaps)
        summary.reserve_snapshots_emitted += len(res.reserve_snapshots)
        summary.lifecycle_events_emitted += len(res.lifecycle_events)
        summary.data_quality_events_emitted += len(res.data_quality_events)
        summary.deduplicated_skipped += res.deduplicated_skipped

    async def run_mock_session(
        self,
        *,
        max_events: int = 8,
        include_pumpportal: bool = True,
    ) -> RecorderSessionSummary:
        """Execute a deterministic offline MOCK collection session end-to-end."""
        self._stop_requested = False
        started = datetime.now(UTC)
        session = CollectorSessionModel(
            session_id=f"mock-{uuid.uuid4().hex[:12]}",
            provider="mock_composite",
            started_at=started,
            status="RUNNING",
        )
        summary = RecorderSessionSummary(session=session)

        async for raw_ev in self.helius_ws.stream_events(max_events=max_events):
            if self._stop_requested:
                break
            res = self.process_raw_message(raw_ev)
            await self._persist(res, summary)

        if include_pumpportal and not self._stop_requested:
            async for sig in self.pumpportal.stream_signals(max_events=2):
                if self._stop_requested:
                    break
                res = self.process_pumpportal_signal(sig)
                await self._persist(res, summary)

        session.ended_at = datetime.now(UTC)
        session.last_slot = self._last_slot
        session.status = "COMPLETED"
        session.received_events = summary.raw_events_processed
        session.persisted_events = summary.chain_events_emitted + summary.swaps_emitted
        return summary

    async def run_live_session(
        self,
        *,
        duration_s: float | None = 30.0,
        max_events: int | None = None,
    ) -> RecorderSessionSummary:
        """Execute a live collection session across Helius WS and PumpPortal."""
        self._stop_requested = False
        started = datetime.now(UTC)
        session = CollectorSessionModel(
            session_id=f"live-{uuid.uuid4().hex[:12]}",
            provider="helius_ws+pumpportal",
            started_at=started,
            status="RUNNING",
        )
        summary = RecorderSessionSummary(session=session)

        async def _consume_ws() -> None:
            async for raw_ev in self.helius_ws.stream_events(max_events=max_events):
                if self._stop_requested:
                    break
                res = self.process_raw_message(raw_ev)
                await self._persist(res, summary)

        async def _consume_pp() -> None:
            async for sig in self.pumpportal.stream_signals(max_events=max_events):
                if self._stop_requested:
                    break
                res = self.process_pumpportal_signal(sig)
                await self._persist(res, summary)

        tasks: list[asyncio.Task[None]] = [asyncio.create_task(_consume_pp())]
        if self.settings.HELIUS_CONFIG.ws_program_subscribe_enabled:
            tasks.append(asyncio.create_task(_consume_ws()))

        try:
            coro = asyncio.gather(*tasks, return_exceptions=True)
            results = await (asyncio.wait_for(coro, timeout=duration_s) if duration_s else coro)
            for item in results:
                if isinstance(item, Exception):
                    summary.errors.append(mask_sensitive_text(f"{type(item).__name__}: {item}"))
        except TimeoutError:
            pass
        finally:
            await self.stop()

        session.ended_at = datetime.now(UTC)
        session.last_slot = self._last_slot
        session.status = "STOPPED" if not summary.errors else "COMPLETED_WITH_ERRORS"
        session.received_events = summary.raw_events_processed
        session.persisted_events = summary.chain_events_emitted + summary.swaps_emitted
        return summary

    async def stop(self) -> None:
        """Gracefully stop adapters and flush durable buffers."""
        self._stop_requested = True
        await self.helius_ws.close()
        await self.helius_laserstream.close()
        await self.pumpportal.close()
        if self.durable_buffer is not None:
            for fn_name in ("flush", "close"):
                fn = getattr(self.durable_buffer, fn_name, None)
                if callable(fn):
                    res = fn()
                    if asyncio.iscoroutine(res):
                        await res
