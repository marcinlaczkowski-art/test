"""Repository for `collector_sessions`, `coverage_gaps`, and `data_quality_events`."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, cast

from data.models import CollectorSessionModel, CoverageGapModel, DataQualityEventModel
from storage.postgres import InMemoryDatabase, StorageBackend
from storage.repositories._helpers import decode_jsonb, encode_jsonb, utc_row_dt

_RecoveryStatus = Literal["GAP_DETECTED", "RECOVERED", "PARTIAL", "UNRECOVERABLE"]
_Severity = Literal["INFO", "WARN", "ERROR", "CRITICAL"]


def _row_to_session(row: dict[str, Any]) -> CollectorSessionModel:
    return CollectorSessionModel(
        session_id=str(row["session_id"]),
        provider=str(row["provider"]),
        started_at=utc_row_dt(row["started_at"]),
        ended_at=utc_row_dt(row["ended_at"]),
        last_slot=row["last_slot"],
        last_signature=row["last_signature"],
        last_event_ts=utc_row_dt(row["last_event_ts"]),
        status=str(row["status"]),
        received_events=int(row["received_events"]),
        persisted_events=int(row["persisted_events"]),
        recovered_events=int(row["recovered_events"]),
        dropped_events=int(row["dropped_events"]),
    )


def _row_to_gap(row: dict[str, Any]) -> CoverageGapModel:
    return CoverageGapModel(
        gap_id=str(row["gap_id"]),
        provider=str(row["provider"]),
        start_slot=row["start_slot"],
        end_slot=row["end_slot"],
        detected_at=utc_row_dt(row["detected_at"]),
        recovery_status=cast(_RecoveryStatus, str(row["recovery_status"])),
        recovered_at=utc_row_dt(row["recovered_at"]),
        details=decode_jsonb(row["details"]),
    )


def _row_to_dq_event(row: dict[str, Any]) -> DataQualityEventModel:
    return DataQualityEventModel(
        event_type=str(row["event_type"]),
        severity=cast(_Severity, str(row["severity"])),
        provider=str(row["provider"]),
        mint=row["mint"],
        slot=row["slot"],
        ts_recv=utc_row_dt(row["ts_recv"]),
        details=decode_jsonb(row["details"]),
    )


class CoverageRepository:
    """Manages collector session checkpoints, gap tracking, and data quality telemetry."""

    def __init__(self, db: StorageBackend) -> None:
        self._db = db

    async def upsert_session(self, session: CollectorSessionModel) -> CollectorSessionModel:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                stored = session.model_copy(deep=True)
                self._db.collector_sessions[session.session_id] = stored
                return stored.model_copy(deep=True)

        row = await self._db.fetchrow(
            """
            INSERT INTO collector_sessions (
                session_id, provider, started_at, ended_at, last_slot,
                last_signature, last_event_ts, status, received_events,
                persisted_events, recovered_events, dropped_events
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
            ON CONFLICT (session_id) DO UPDATE SET
                ended_at = COALESCE(EXCLUDED.ended_at, collector_sessions.ended_at),
                last_slot = COALESCE(EXCLUDED.last_slot, collector_sessions.last_slot),
                last_signature = COALESCE(EXCLUDED.last_signature, collector_sessions.last_signature),
                last_event_ts = COALESCE(EXCLUDED.last_event_ts, collector_sessions.last_event_ts),
                status = EXCLUDED.status,
                received_events = EXCLUDED.received_events,
                persisted_events = EXCLUDED.persisted_events,
                recovered_events = EXCLUDED.recovered_events,
                dropped_events = EXCLUDED.dropped_events
            RETURNING session_id, provider, started_at, ended_at, last_slot,
                      last_signature, last_event_ts, status, received_events,
                      persisted_events, recovered_events, dropped_events;
            """,
            session.session_id,
            session.provider,
            session.started_at,
            session.ended_at,
            session.last_slot,
            session.last_signature,
            session.last_event_ts,
            session.status,
            session.received_events,
            session.persisted_events,
            session.recovered_events,
            session.dropped_events,
        )
        assert row is not None
        return _row_to_session(row)

    async def get_session(self, session_id: str) -> CollectorSessionModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            s = self._db.collector_sessions.get(session_id)
            return s.model_copy(deep=True) if s is not None else None

        row = await self._db.fetchrow(
            """
            SELECT session_id, provider, started_at, ended_at, last_slot,
                   last_signature, last_event_ts, status, received_events,
                   persisted_events, recovered_events, dropped_events
            FROM collector_sessions
            WHERE session_id = $1;
            """,
            session_id,
        )
        return _row_to_session(row) if row is not None else None

    async def get_latest_session(self, provider: str) -> CollectorSessionModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = [
                s.model_copy(deep=True)
                for s in self._db.collector_sessions.values()
                if s.provider == provider
            ]
            if not items:
                return None
            items.sort(key=lambda s: s.started_at, reverse=True)
            return items[0]

        row = await self._db.fetchrow(
            """
            SELECT session_id, provider, started_at, ended_at, last_slot,
                   last_signature, last_event_ts, status, received_events,
                   persisted_events, recovered_events, dropped_events
            FROM collector_sessions
            WHERE provider = $1
            ORDER BY started_at DESC
            LIMIT 1;
            """,
            provider,
        )
        return _row_to_session(row) if row is not None else None

    async def update_session_checkpoint(
        self,
        session_id: str,
        *,
        last_slot: int | None = None,
        last_signature: str | None = None,
        last_event_ts: datetime | None = None,
        status: str | None = None,
        ended_at: datetime | None = None,
        received_delta: int = 0,
        persisted_delta: int = 0,
        recovered_delta: int = 0,
        dropped_delta: int = 0,
    ) -> CollectorSessionModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                existing = self._db.collector_sessions.get(session_id)
                if existing is None:
                    return None
                updated = existing.model_copy(
                    update={
                        "last_slot": last_slot if last_slot is not None else existing.last_slot,
                        "last_signature": (
                            last_signature if last_signature is not None else existing.last_signature
                        ),
                        "last_event_ts": (
                            last_event_ts if last_event_ts is not None else existing.last_event_ts
                        ),
                        "status": status if status is not None else existing.status,
                        "ended_at": ended_at if ended_at is not None else existing.ended_at,
                        "received_events": existing.received_events + received_delta,
                        "persisted_events": existing.persisted_events + persisted_delta,
                        "recovered_events": existing.recovered_events + recovered_delta,
                        "dropped_events": existing.dropped_events + dropped_delta,
                    }
                )
                self._db.collector_sessions[session_id] = updated
                return updated.model_copy(deep=True)

        row = await self._db.fetchrow(
            """
            UPDATE collector_sessions
            SET last_slot = COALESCE($2::BIGINT, last_slot),
                last_signature = COALESCE($3::TEXT, last_signature),
                last_event_ts = COALESCE($4::TIMESTAMPTZ, last_event_ts),
                status = COALESCE($5::TEXT, status),
                ended_at = COALESCE($6::TIMESTAMPTZ, ended_at),
                received_events = received_events + $7::BIGINT,
                persisted_events = persisted_events + $8::BIGINT,
                recovered_events = recovered_events + $9::BIGINT,
                dropped_events = dropped_events + $10::BIGINT
            WHERE session_id = $1::TEXT
            RETURNING session_id, provider, started_at, ended_at, last_slot,
                      last_signature, last_event_ts, status, received_events,
                      persisted_events, recovered_events, dropped_events;
            """,
            session_id,
            last_slot,
            last_signature,
            last_event_ts,
            status,
            ended_at,
            received_delta,
            persisted_delta,
            recovered_delta,
            dropped_delta,
        )
        return _row_to_session(row) if row is not None else None

    async def upsert_gap(self, gap: CoverageGapModel) -> CoverageGapModel:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                stored = gap.model_copy(deep=True)
                self._db.coverage_gaps[gap.gap_id] = stored
                return stored.model_copy(deep=True)

        row = await self._db.fetchrow(
            """
            INSERT INTO coverage_gaps (
                gap_id, provider, start_slot, end_slot, detected_at,
                recovery_status, recovered_at, details
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
            ON CONFLICT (gap_id) DO UPDATE SET
                start_slot = COALESCE(EXCLUDED.start_slot, coverage_gaps.start_slot),
                end_slot = COALESCE(EXCLUDED.end_slot, coverage_gaps.end_slot),
                recovery_status = EXCLUDED.recovery_status,
                recovered_at = COALESCE(EXCLUDED.recovered_at, coverage_gaps.recovered_at),
                details = EXCLUDED.details
            RETURNING gap_id, provider, start_slot, end_slot, detected_at,
                      recovery_status, recovered_at, details;
            """,
            gap.gap_id,
            gap.provider,
            gap.start_slot,
            gap.end_slot,
            gap.detected_at,
            gap.recovery_status,
            gap.recovered_at,
            encode_jsonb(gap.details),
        )
        assert row is not None
        return _row_to_gap(row)

    async def get_gap(self, gap_id: str) -> CoverageGapModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            g = self._db.coverage_gaps.get(gap_id)
            return g.model_copy(deep=True) if g is not None else None

        row = await self._db.fetchrow(
            """
            SELECT gap_id, provider, start_slot, end_slot, detected_at,
                   recovery_status, recovered_at, details
            FROM coverage_gaps
            WHERE gap_id = $1;
            """,
            gap_id,
        )
        return _row_to_gap(row) if row is not None else None

    async def list_gaps(
        self,
        *,
        provider: str | None = None,
        recovery_status: str | None = None,
        limit: int = 500,
    ) -> list[CoverageGapModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = list(self._db.coverage_gaps.values())
            if provider is not None:
                items = [g for g in items if g.provider == provider]
            if recovery_status is not None:
                items = [g for g in items if g.recovery_status == recovery_status]
            items.sort(key=lambda g: g.detected_at, reverse=True)
            return [g.model_copy(deep=True) for g in items[:limit]]

        clauses: list[str] = []
        args: list[Any] = []
        if provider is not None:
            args.append(provider)
            clauses.append(f"provider = ${len(args)}")
        if recovery_status is not None:
            args.append(recovery_status)
            clauses.append(f"recovery_status = ${len(args)}")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(limit)
        rows = await self._db.fetch(
            f"""
            SELECT gap_id, provider, start_slot, end_slot, detected_at,
                   recovery_status, recovered_at, details
            FROM coverage_gaps
            {where_sql}
            ORDER BY detected_at DESC
            LIMIT ${len(args)};
            """,
            *args,
        )
        return [_row_to_gap(r) for r in rows]

    async def record_data_quality_event(self, event: DataQualityEventModel) -> int:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                dq_id = self._db.next_dq_id()
                self._db.data_quality_events.append((dq_id, event.model_copy(deep=True)))
                return dq_id

        row_id = await self._db.fetchval(
            """
            INSERT INTO data_quality_events (
                event_type, severity, provider, mint, slot, ts_recv, details
            ) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
            RETURNING id;
            """,
            event.event_type,
            event.severity,
            event.provider,
            event.mint,
            event.slot,
            event.ts_recv,
            encode_jsonb(event.details),
        )
        return int(row_id)

    async def list_data_quality_events(
        self,
        *,
        provider: str | None = None,
        event_type: str | None = None,
        severity: str | None = None,
        mint: str | None = None,
        limit: int = 500,
    ) -> list[DataQualityEventModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = [ev for _, ev in self._db.data_quality_events]
            if provider is not None:
                items = [e for e in items if e.provider == provider]
            if event_type is not None:
                items = [e for e in items if e.event_type == event_type]
            if severity is not None:
                items = [e for e in items if e.severity == severity]
            if mint is not None:
                items = [e for e in items if e.mint == mint]
            items.sort(key=lambda e: e.ts_recv, reverse=True)
            return [e.model_copy(deep=True) for e in items[:limit]]

        clauses: list[str] = []
        args: list[Any] = []
        if provider is not None:
            args.append(provider)
            clauses.append(f"provider = ${len(args)}")
        if event_type is not None:
            args.append(event_type)
            clauses.append(f"event_type = ${len(args)}")
        if severity is not None:
            args.append(severity)
            clauses.append(f"severity = ${len(args)}")
        if mint is not None:
            args.append(mint)
            clauses.append(f"mint = ${len(args)}")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(limit)
        rows = await self._db.fetch(
            f"""
            SELECT event_type, severity, provider, mint, slot, ts_recv, details
            FROM data_quality_events
            {where_sql}
            ORDER BY ts_recv DESC
            LIMIT ${len(args)};
            """,
            *args,
        )
        return [_row_to_dq_event(r) for r in rows]
