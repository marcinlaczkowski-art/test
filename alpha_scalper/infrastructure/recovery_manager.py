"""Gap recovery coordinator: GAP_DETECTED -> RPS-budgeted backfill -> deduplication -> status update."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from config.settings import mask_sensitive_text
from data.checkpoint_manager import CheckpointManager
from data.event_deduplicator import DeduplicationResult, EventDeduplicator
from data.models import (
    CommitmentLevel,
    CoverageGapModel,
    DataQualityEventModel,
    DataQualityFlag,
    IngestMode,
    MarketType,
    SwapSide,
)

if not CoverageGapModel.__pydantic_complete__:
    CoverageGapModel.model_rebuild(_types_namespace={"Literal": Literal})
if not DataQualityEventModel.__pydantic_complete__:
    DataQualityEventModel.model_rebuild(_types_namespace={"Literal": Literal})
from infrastructure.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from infrastructure.connection_manager import ConnectionManager
from infrastructure.data_quality_monitor import DataQualityMonitor
from infrastructure.retry_manager import RetryManager

logger = logging.getLogger(__name__)


class BackfillBatchResult(BaseModel):
    """Structured return type for backfill callbacks."""

    model_config = ConfigDict(extra="forbid")

    events: list[dict[str, Any]] = Field(default_factory=list)
    complete: bool = True
    missing_slots: list[int] = Field(default_factory=list)
    error: str | None = None


class RecoveryOutcome(BaseModel):
    """Summary of one `RecoveryManager.recover_gap()` execution."""

    model_config = ConfigDict(extra="forbid")

    gap: CoverageGapModel
    fetched_count: int = 0
    deduplicated_count: int = 0
    duplicate_count: int = 0
    results: list[DeduplicationResult] = Field(default_factory=list)
    error: str | None = None


BackfillFn = Callable[
    [CoverageGapModel, int, int],
    Awaitable[BackfillBatchResult | Sequence[dict[str, Any]] | dict[str, Any]]
    | BackfillBatchResult
    | Sequence[dict[str, Any]]
    | dict[str, Any],
]


class RecoveryManager:
    """Coordinates slot-gap recovery within RPS budgets and updates gap/quality state."""

    def __init__(
        self,
        *,
        connection_manager: ConnectionManager,
        deduplicator: EventDeduplicator,
        data_quality_monitor: DataQualityMonitor | None = None,
        checkpoint_manager: CheckpointManager | None = None,
        retry_manager: RetryManager | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        rate_limit_provider: str = "helius_backfill",
        max_slot_span_per_gap: int = 1500,
    ) -> None:
        if max_slot_span_per_gap < 1:
            raise ValueError("max_slot_span_per_gap must be >= 1")
        self.connection_manager = connection_manager
        self.deduplicator = deduplicator
        self.data_quality_monitor = data_quality_monitor
        self.checkpoint_manager = checkpoint_manager
        self.retry_manager = retry_manager
        self.circuit_breaker = circuit_breaker
        self.rate_limit_provider = rate_limit_provider
        self.max_slot_span_per_gap = max_slot_span_per_gap

    def _normalize_batch_result(
        self,
        raw: BackfillBatchResult | Sequence[dict[str, Any]] | dict[str, Any],
    ) -> BackfillBatchResult:
        if isinstance(raw, BackfillBatchResult):
            return raw
        if isinstance(raw, dict):
            return BackfillBatchResult.model_validate(raw)
        return BackfillBatchResult(events=[dict(item) for item in raw], complete=True)

    async def _invoke_backfill(
        self,
        backfill_fn: BackfillFn,
        gap: CoverageGapModel,
        start_slot: int,
        end_slot: int,
    ) -> BackfillBatchResult:
        async def _call_once() -> BackfillBatchResult:
            await self.connection_manager.acquire_rate_limit(self.rate_limit_provider)
            res = backfill_fn(gap, start_slot, end_slot)
            if inspect.isawaitable(res):
                res = await res
            return self._normalize_batch_result(res)

        async def _guarded() -> BackfillBatchResult:
            if self.circuit_breaker is not None:
                return await self.circuit_breaker.call(_call_once)
            return await _call_once()

        if self.retry_manager is not None:
            return await self.retry_manager.execute(
                _guarded,
                operation=f"backfill_gap:{gap.gap_id}",
                provider=gap.provider,
                non_retryable_exceptions=(CircuitBreakerOpenError,),
            )
        return await _guarded()

    def _ingest_backfill_event(
        self,
        gap: CoverageGapModel,
        item: dict[str, Any],
    ) -> DeduplicationResult:
        now_utc = datetime.now(UTC)
        commitment_raw = item.get("commitment", CommitmentLevel.CONFIRMED)
        commitment = (
            commitment_raw
            if isinstance(commitment_raw, CommitmentLevel)
            else CommitmentLevel(str(commitment_raw))
        )
        dq_raw = item.get("data_quality", DataQualityFlag.GAP_RECOVERED)
        data_quality = (
            dq_raw if isinstance(dq_raw, DataQualityFlag) else DataQualityFlag(str(dq_raw))
        )
        market_type_raw = item.get("market_type")
        market_type = (
            market_type_raw
            if isinstance(market_type_raw, MarketType) or market_type_raw is None
            else MarketType(str(market_type_raw))
        )
        side_raw = item.get("side")
        side = (
            side_raw
            if isinstance(side_raw, SwapSide) or side_raw is None
            else SwapSide(str(side_raw).upper())
        )
        price_raw = item.get("price")
        price = Decimal(str(price_raw)) if price_raw is not None else None
        q_ui_raw = item.get("quote_amount_ui")
        q_ui = Decimal(str(q_ui_raw)) if q_ui_raw is not None else None
        t_ui_raw = item.get("token_amount_ui")
        t_ui = Decimal(str(t_ui_raw)) if t_ui_raw is not None else None

        # Section 3.1 / 6.5 / 8: BACKFILL events MUST have availability_ts=None.
        return self.deduplicator.ingest(
            provider=str(item.get("provider") or gap.provider),
            signature=str(item["signature"]),
            event_type=str(item.get("event_type") or "BACKFILL_EVENT"),
            payload=dict(item.get("payload") or item),
            ts_recv=item.get("ts_recv") or now_utc,
            ts_published=item.get("ts_published"),
            ts_chain=item.get("ts_chain"),
            slot=item.get("slot"),
            tx_index=item.get("tx_index"),
            instruction_index=item.get("instruction_index"),
            inner_instruction_index=item.get("inner_instruction_index"),
            event_index=item.get("event_index"),
            program_id=str(
                item.get("program_id") or "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
            ),
            provider_message_id=item.get("provider_message_id"),
            commitment=commitment,
            ingest_mode=IngestMode.BACKFILL,
            data_quality=data_quality,
            availability_ts=None,
            api_event_index=item.get("api_event_index"),
            mint=item.get("mint"),
            market_id=item.get("market_id"),
            market_type=market_type,
            pool_address=item.get("pool_address"),
            instruction_type=item.get("instruction_type"),
            side=side,
            quote_mint=item.get("quote_mint"),
            quote_decimals=int(item.get("quote_decimals", 9)),
            token_decimals=int(item.get("token_decimals", 6)),
            quote_amount_raw=item.get("quote_amount_raw"),
            quote_amount_ui=q_ui,
            token_amount_raw=item.get("token_amount_raw"),
            token_amount_ui=t_ui,
            price=price,
            trader=item.get("trader"),
            trader_api=item.get("trader_api"),
        )

    async def recover_gap(
        self,
        gap: CoverageGapModel,
        backfill_fn: BackfillFn,
        *,
        persist_fn: Callable[[list[DeduplicationResult]], Awaitable[Any] | Any] | None = None,
    ) -> RecoveryOutcome:
        """Backfill, normalize, deduplicate, and classify a `GAP_DETECTED` window."""
        now_utc = datetime.now(UTC)
        if gap.start_slot is None or gap.end_slot is None or gap.end_slot < gap.start_slot:
            updated = gap.model_copy(
                update={
                    "recovery_status": "UNRECOVERABLE",
                    "recovered_at": now_utc,
                    "details": {**gap.details, "recovery_error": "unbounded_or_invalid_slot_range"},
                }
            )
            if self.data_quality_monitor is not None:
                self.data_quality_monitor.record(
                    "UNRECOVERABLE",
                    "ERROR",
                    gap.provider,
                    slot=gap.start_slot,
                    ts_recv=now_utc,
                    details={"gap_id": gap.gap_id, "reason": "unbounded_or_invalid_slot_range"},
                )
            return RecoveryOutcome(
                gap=updated,
                error="unbounded_or_invalid_slot_range",
            )

        chunks: list[tuple[int, int]] = []
        cursor = gap.start_slot
        while cursor <= gap.end_slot:
            chunk_end = min(gap.end_slot, cursor + self.max_slot_span_per_gap - 1)
            chunks.append((cursor, chunk_end))
            cursor = chunk_end + 1

        all_results: list[DeduplicationResult] = []
        succeeded_chunks = 0
        failed_chunks = 0
        any_incomplete = False
        missing_slots: list[int] = []
        last_error: str | None = None

        for chunk_start, chunk_end in chunks:
            try:
                batch = await self._invoke_backfill(backfill_fn, gap, chunk_start, chunk_end)
            except Exception as exc:
                failed_chunks += 1
                last_error = mask_sensitive_text(f"{type(exc).__name__}: {exc}")[:400]
                logger.warning(
                    "Backfill chunk [%d, %d] failed for gap %s: %s",
                    chunk_start,
                    chunk_end,
                    gap.gap_id,
                    last_error,
                )
                continue

            succeeded_chunks += 1
            if not batch.complete:
                any_incomplete = True
            if batch.missing_slots:
                missing_slots.extend(batch.missing_slots)
            if batch.error:
                last_error = mask_sensitive_text(batch.error)[:400]

            chunk_results = [self._ingest_backfill_event(gap, item) for item in batch.events]
            if persist_fn is not None and chunk_results:
                persist_res = persist_fn(chunk_results)
                if inspect.isawaitable(persist_res):
                    await persist_res
            all_results.extend(chunk_results)

        fetched_count = len(all_results)
        deduplicated_count = sum(1 for r in all_results if not r.is_duplicate)
        duplicate_count = fetched_count - deduplicated_count

        finished_at = datetime.now(UTC)
        if succeeded_chunks == 0 and failed_chunks > 0:
            final_status = "UNRECOVERABLE"
        elif failed_chunks > 0 or any_incomplete or missing_slots:
            final_status = "PARTIAL"
        else:
            final_status = "RECOVERED"

        updated_gap = gap.model_copy(
            update={
                "recovery_status": final_status,
                "recovered_at": finished_at,
                "details": {
                    **gap.details,
                    "chunks_total": len(chunks),
                    "chunks_succeeded": succeeded_chunks,
                    "chunks_failed": failed_chunks,
                    "fetched_count": fetched_count,
                    "deduplicated_count": deduplicated_count,
                    "duplicate_count": duplicate_count,
                    "missing_slots": missing_slots,
                    "last_error": last_error,
                },
            }
        )

        if self.data_quality_monitor is not None:
            if final_status == "RECOVERED":
                self.data_quality_monitor.mark_gap_recovered(gap.gap_id)
                self.data_quality_monitor.record(
                    "GAP_RECOVERED",
                    "INFO",
                    gap.provider,
                    slot=gap.start_slot,
                    ts_recv=finished_at,
                    details={
                        "gap_id": gap.gap_id,
                        "start_slot": gap.start_slot,
                        "end_slot": gap.end_slot,
                        "deduplicated_count": deduplicated_count,
                    },
                )
            elif final_status == "PARTIAL":
                self.data_quality_monitor.record(
                    "GAP_PARTIAL",
                    "ERROR",
                    gap.provider,
                    slot=gap.start_slot,
                    ts_recv=finished_at,
                    details={
                        "gap_id": gap.gap_id,
                        "start_slot": gap.start_slot,
                        "end_slot": gap.end_slot,
                        "missing_slots": missing_slots,
                        "last_error": last_error,
                    },
                )
            else:
                self.data_quality_monitor.record(
                    "UNRECOVERABLE",
                    "ERROR",
                    gap.provider,
                    slot=gap.start_slot,
                    ts_recv=finished_at,
                    details={
                        "gap_id": gap.gap_id,
                        "start_slot": gap.start_slot,
                        "end_slot": gap.end_slot,
                        "last_error": last_error,
                    },
                )

        if self.checkpoint_manager is not None and deduplicated_count > 0:
            self.checkpoint_manager.increment_counters(gap.provider, recovered=deduplicated_count)

        return RecoveryOutcome(
            gap=updated_gap,
            fetched_count=fetched_count,
            deduplicated_count=deduplicated_count,
            duplicate_count=duplicate_count,
            results=all_results,
            error=last_error,
        )
