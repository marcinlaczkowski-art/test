"""Fail-closed data quality event tracking and research window validation (Section 3.2)."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from data.models import CoverageGapModel, DataQualityEventModel, ensure_utc

if not DataQualityEventModel.__pydantic_complete__:
    DataQualityEventModel.model_rebuild(_types_namespace={"Literal": Literal})
if not CoverageGapModel.__pydantic_complete__:
    CoverageGapModel.model_rebuild(_types_namespace={"Literal": Literal})

logger = logging.getLogger(__name__)

RESEARCH_CONTAMINATING_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "LOG_TRUNCATED",
        "GAP_DETECTED",
        "GAP_PARTIAL",
        "UNRECOVERABLE",
        "UNKNOWN_INSTRUCTION",
        "FOREIGN_POOL_IGNORED",
        "NON_WSOL_QUOTE",
        "NON_STANDARD_CURVE",
        "SLOT_REORGED",
        "CORRUPT_SPOOL_RECORD",
        "INCOMPLETE",
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DataQualityMonitor:
    """Records stream/decoder anomalies and enforces Fail-Closed research cleanliness."""

    def __init__(
        self,
        *,
        contaminating_types: frozenset[str] = RESEARCH_CONTAMINATING_EVENT_TYPES,
        on_event: Callable[[DataQualityEventModel], Any] | None = None,
    ) -> None:
        self._contaminating_types = contaminating_types
        self._on_event = on_event
        self._events: list[DataQualityEventModel] = []
        self._resolved_gap_ids: set[str] = set()

    @property
    def events(self) -> list[DataQualityEventModel]:
        return list(self._events)

    def record_event(self, event: DataQualityEventModel) -> DataQualityEventModel:
        """Store a validated `DataQualityEventModel` and notify optional sink."""
        self._events.append(event)
        if self._on_event is not None:
            self._on_event(event)
        return event

    def record(
        self,
        event_type: str,
        severity: Literal["INFO", "WARN", "ERROR", "CRITICAL"],
        provider: str,
        *,
        mint: str | None = None,
        slot: int | None = None,
        ts_recv: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> DataQualityEventModel:
        """Create and record a `DataQualityEventModel`."""
        ts = ensure_utc(ts_recv) if ts_recv is not None else _utc_now()
        assert ts is not None
        event = DataQualityEventModel(
            event_type=event_type,
            severity=severity,
            provider=provider,
            mint=mint,
            slot=slot,
            ts_recv=ts,
            details=dict(details or {}),
        )
        return self.record_event(event)

    def record_log_truncated(
        self,
        provider: str,
        *,
        mint: str | None = None,
        slot: int | None = None,
        ts_recv: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> DataQualityEventModel:
        return self.record(
            "LOG_TRUNCATED", "ERROR", provider, mint=mint, slot=slot, ts_recv=ts_recv, details=details
        )

    def record_gap_detected(
        self,
        provider: str,
        *,
        gap: CoverageGapModel | None = None,
        mint: str | None = None,
        slot: int | None = None,
        ts_recv: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> DataQualityEventModel:
        merged_details = dict(details or {})
        resolved_slot = slot
        resolved_ts = ts_recv
        if gap is not None:
            merged_details.setdefault("gap_id", gap.gap_id)
            merged_details.setdefault("start_slot", gap.start_slot)
            merged_details.setdefault("end_slot", gap.end_slot)
            merged_details.setdefault("recovery_status", gap.recovery_status)
            if resolved_slot is None:
                resolved_slot = gap.start_slot
            if resolved_ts is None:
                resolved_ts = gap.detected_at
        return self.record(
            "GAP_DETECTED",
            "ERROR",
            provider,
            mint=mint,
            slot=resolved_slot,
            ts_recv=resolved_ts,
            details=merged_details,
        )

    def record_unknown_instruction(
        self,
        provider: str,
        *,
        mint: str | None = None,
        slot: int | None = None,
        ts_recv: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> DataQualityEventModel:
        return self.record(
            "UNKNOWN_INSTRUCTION",
            "WARN",
            provider,
            mint=mint,
            slot=slot,
            ts_recv=ts_recv,
            details=details,
        )

    def record_foreign_pool_ignored(
        self,
        provider: str,
        *,
        mint: str | None = None,
        slot: int | None = None,
        ts_recv: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> DataQualityEventModel:
        return self.record(
            "FOREIGN_POOL_IGNORED",
            "WARN",
            provider,
            mint=mint,
            slot=slot,
            ts_recv=ts_recv,
            details=details,
        )

    def record_non_wsol_quote(
        self,
        provider: str,
        *,
        mint: str | None = None,
        slot: int | None = None,
        ts_recv: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> DataQualityEventModel:
        return self.record(
            "NON_WSOL_QUOTE",
            "WARN",
            provider,
            mint=mint,
            slot=slot,
            ts_recv=ts_recv,
            details=details,
        )

    def record_non_standard_curve(
        self,
        provider: str,
        *,
        mint: str | None = None,
        slot: int | None = None,
        ts_recv: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> DataQualityEventModel:
        return self.record(
            "NON_STANDARD_CURVE",
            "WARN",
            provider,
            mint=mint,
            slot=slot,
            ts_recv=ts_recv,
            details=details,
        )

    def record_slot_reorged(
        self,
        provider: str,
        *,
        mint: str | None = None,
        slot: int | None = None,
        ts_recv: datetime | None = None,
        details: dict[str, Any] | None = None,
    ) -> DataQualityEventModel:
        return self.record(
            "SLOT_REORGED",
            "ERROR",
            provider,
            mint=mint,
            slot=slot,
            ts_recv=ts_recv,
            details=details,
        )

    def mark_gap_recovered(self, gap_id: str) -> None:
        """Mark a previously recorded `GAP_DETECTED` gap as fully recovered."""
        self._resolved_gap_ids.add(gap_id)

    @staticmethod
    def _event_overlaps_window(
        event: DataQualityEventModel,
        start_ts: datetime,
        end_ts: datetime,
    ) -> bool:
        if start_ts <= event.ts_recv <= end_ts:
            return True
        ev_start_raw = event.details.get("window_start_ts")
        ev_end_raw = event.details.get("window_end_ts")
        if isinstance(ev_start_raw, str) and isinstance(ev_end_raw, str):
            try:
                ev_start = ensure_utc(datetime.fromisoformat(ev_start_raw))
                ev_end = ensure_utc(datetime.fromisoformat(ev_end_raw))
                if ev_start is not None and ev_end is not None:
                    return ev_start <= end_ts and ev_end >= start_ts
            except ValueError:
                return True
        return False

    def is_window_research_clean(
        self,
        mint: str,
        start_ts: datetime,
        end_ts: datetime,
    ) -> tuple[bool, list[str]]:
        """Return `(clean, reasons)` for `[start_ts, end_ts]` under Fail-Closed policy (Section 3.2)."""
        start_utc = ensure_utc(start_ts)
        end_utc = ensure_utc(end_ts)
        if start_utc is None or end_utc is None:
            raise ValueError("start_ts and end_ts must be timezone-aware UTC datetimes.")
        if end_utc < start_utc:
            raise ValueError("end_ts must be >= start_ts.")

        reasons: list[str] = []
        for ev in self._events:
            if ev.event_type not in self._contaminating_types:
                continue
            if ev.mint is not None and ev.mint != mint:
                continue
            if not self._event_overlaps_window(ev, start_utc, end_utc):
                continue
            if ev.event_type == "GAP_DETECTED":
                gap_id = ev.details.get("gap_id")
                if isinstance(gap_id, str) and gap_id in self._resolved_gap_ids:
                    continue

            scope = f"mint={ev.mint}" if ev.mint is not None else "global_stream"
            slot_part = f", slot={ev.slot}" if ev.slot is not None else ""
            reasons.append(f"{ev.event_type} ({scope}{slot_part}, provider={ev.provider})")

        if reasons:
            # Preserve insertion order while deduplicating identical reason strings.
            deduped_reasons = list(dict.fromkeys(reasons))
            return False, deduped_reasons
        return True, []

    def summary(self) -> dict[str, Any]:
        """Return counts grouped by event_type and severity."""
        by_type = Counter(e.event_type for e in self._events)
        by_severity = Counter(e.severity for e in self._events)
        return {
            "total_events": len(self._events),
            "by_event_type": dict(by_type),
            "by_severity": dict(by_severity),
            "resolved_gap_ids": sorted(self._resolved_gap_ids),
        }
