"""Repository for `raw_events`, `event_keys`, `chain_events`, and canonical swap trader merging."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from data.models import (
    CanonicalEventKey,
    ChainEventModel,
    CommitmentLevel,
    DataQualityFlag,
    DedupConfidence,
    IngestMode,
    RawEventModel,
)
from storage.postgres import InMemoryDatabase, StorageBackend
from storage.repositories._helpers import (
    decode_jsonb,
    encode_jsonb,
    merge_swap_traders_in_db,
    utc_row_dt,
)

_INSERT_RAW_EVENT_SQL = """
    INSERT INTO raw_events (
        id, provider, provider_message_id, event_type, payload, payload_hash,
        ts_recv, ts_published, slot, signature, commitment, ingest_mode,
        collector_instance_id, decoder_version, created_at
    ) VALUES (
        $1, $2, $3, $4, $5::jsonb, $6,
        $7, $8, $9, $10, $11, $12,
        $13, $14, $15
    )
    ON CONFLICT (id, ts_recv) DO NOTHING
    RETURNING id;
"""

_INSERT_EVENT_KEY_SQL = """
    INSERT INTO event_keys (
        event_key, signature, instruction_index, inner_instruction_index,
        event_index, first_seen_at, first_provider, dedup_confidence
    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
    ON CONFLICT (event_key) DO NOTHING
    RETURNING event_key, signature, instruction_index, inner_instruction_index,
              event_index, first_seen_at, first_provider, dedup_confidence;
"""

_SELECT_EVENT_KEY_SQL = """
    SELECT event_key, signature, instruction_index, inner_instruction_index,
           event_index, first_seen_at, first_provider, dedup_confidence
    FROM event_keys
    WHERE event_key = $1;
"""


def _raw_event_params(event: RawEventModel) -> tuple[Any, ...]:
    return (
        event.id,
        event.provider,
        event.provider_message_id,
        event.event_type,
        encode_jsonb(event.payload),
        event.payload_hash,
        event.ts_recv,
        event.ts_published,
        event.slot,
        event.signature,
        event.commitment.value,
        event.ingest_mode.value,
        event.collector_instance_id,
        event.decoder_version,
        event.created_at,
    )


def _event_key_params(key: CanonicalEventKey) -> tuple[Any, ...]:
    return (
        key.event_key,
        key.signature,
        key.instruction_index,
        key.inner_instruction_index,
        key.event_index,
        key.first_seen_at,
        key.first_provider,
        key.dedup_confidence.value,
    )


def _row_to_raw_event(row: dict[str, Any]) -> RawEventModel:
    return RawEventModel(
        id=str(row["id"]),
        provider=str(row["provider"]),
        provider_message_id=row["provider_message_id"],
        event_type=str(row["event_type"]),
        payload=decode_jsonb(row["payload"]),
        payload_hash=str(row["payload_hash"]),
        ts_recv=utc_row_dt(row["ts_recv"]),
        ts_published=utc_row_dt(row["ts_published"]),
        slot=row["slot"],
        signature=row["signature"],
        commitment=CommitmentLevel(str(row["commitment"])),
        ingest_mode=IngestMode(str(row["ingest_mode"])),
        collector_instance_id=str(row["collector_instance_id"]),
        decoder_version=str(row["decoder_version"]),
        created_at=utc_row_dt(row["created_at"]),
    )


def _row_to_event_key(row: dict[str, Any]) -> CanonicalEventKey:
    return CanonicalEventKey(
        event_key=str(row["event_key"]),
        signature=str(row["signature"]),
        instruction_index=row["instruction_index"],
        inner_instruction_index=row["inner_instruction_index"],
        event_index=row["event_index"],
        first_seen_at=utc_row_dt(row["first_seen_at"]),
        first_provider=str(row["first_provider"]),
        dedup_confidence=DedupConfidence(str(row["dedup_confidence"])),
    )


def _row_to_chain_event(row: dict[str, Any]) -> ChainEventModel:
    return ChainEventModel(
        event_key=str(row["event_key"]),
        signature=str(row["signature"]),
        slot=row["slot"],
        tx_index=row["tx_index"],
        instruction_index=row["instruction_index"],
        inner_instruction_index=row["inner_instruction_index"],
        event_index=row["event_index"],
        program_id=str(row["program_id"]),
        event_type=str(row["event_type"]),
        ts_chain=utc_row_dt(row["ts_chain"]),
        ts_recv=utc_row_dt(row["ts_recv"]),
        commitment=CommitmentLevel(str(row["commitment"])),
        ingest_mode=IngestMode(str(row["ingest_mode"])),
        data_quality=DataQualityFlag(str(row["data_quality"])),
        availability_ts=utc_row_dt(row["availability_ts"]),
        process_monotonic_ns=int(row["process_monotonic_ns"]),
        collector_instance_id=str(row["collector_instance_id"]),
        boot_id=str(row["boot_id"]),
        raw_payload_reference=str(row["raw_payload_reference"]),
    )


class RawEventRepository:
    """Persists raw provider payloads, canonical event keys, and canonical chain events."""

    def __init__(self, db: StorageBackend) -> None:
        self._db = db

    async def insert_raw_event(self, event: RawEventModel) -> bool:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            pk = (event.id, event.ts_recv)
            async with self._db.lock:
                if pk in self._db.raw_events:
                    return False
                self._db.raw_events[pk] = event.model_copy(deep=True)
                return True

        row = await self._db.fetchrow(_INSERT_RAW_EVENT_SQL, *_raw_event_params(event))
        return row is not None

    async def insert_raw_events_batch(self, events: Sequence[RawEventModel]) -> int:
        if not events:
            return 0
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            inserted = 0
            async with self._db.lock:
                for event in events:
                    pk = (event.id, event.ts_recv)
                    if pk not in self._db.raw_events:
                        self._db.raw_events[pk] = event.model_copy(deep=True)
                        inserted += 1
            return inserted

        inserted = 0
        async with self._db.transaction() as conn:
            for event in events:
                row = await conn.fetchrow(_INSERT_RAW_EVENT_SQL, *_raw_event_params(event))
                if row is not None:
                    inserted += 1
        return inserted

    async def list_raw_events(
        self,
        *,
        provider: str | None = None,
        signature: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        limit: int = 500,
    ) -> list[RawEventModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = list(self._db.raw_events.values())
            if provider is not None:
                items = [e for e in items if e.provider == provider]
            if signature is not None:
                items = [e for e in items if e.signature == signature]
            if start_time is not None:
                items = [e for e in items if e.ts_recv >= start_time]
            if end_time is not None:
                items = [e for e in items if e.ts_recv <= end_time]
            items.sort(key=lambda e: e.ts_recv)
            return [e.model_copy(deep=True) for e in items[:limit]]

        clauses: list[str] = []
        args: list[Any] = []
        if provider is not None:
            args.append(provider)
            clauses.append(f"provider = ${len(args)}")
        if signature is not None:
            args.append(signature)
            clauses.append(f"signature = ${len(args)}")
        if start_time is not None:
            args.append(start_time)
            clauses.append(f"ts_recv >= ${len(args)}")
        if end_time is not None:
            args.append(end_time)
            clauses.append(f"ts_recv <= ${len(args)}")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(limit)
        rows = await self._db.fetch(
            f"""
            SELECT id, provider, provider_message_id, event_type, payload, payload_hash,
                   ts_recv, ts_published, slot, signature, commitment, ingest_mode,
                   collector_instance_id, decoder_version, created_at
            FROM raw_events
            {where_sql}
            ORDER BY ts_recv ASC
            LIMIT ${len(args)};
            """,
            *args,
        )
        return [_row_to_raw_event(r) for r in rows]

    async def register_event_key(self, key: CanonicalEventKey) -> tuple[bool, CanonicalEventKey]:
        """Insert canonical event_key or return existing CanonicalEventKey on conflict."""
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                existing = self._db.event_keys.get(key.event_key)
                if existing is not None:
                    return False, existing.model_copy(deep=True)
                stored = key.model_copy(deep=True)
                self._db.event_keys[key.event_key] = stored
                return True, stored.model_copy(deep=True)

        row = await self._db.fetchrow(_INSERT_EVENT_KEY_SQL, *_event_key_params(key))
        if row is not None:
            return True, _row_to_event_key(row)

        existing_row = await self._db.fetchrow(_SELECT_EVENT_KEY_SQL, key.event_key)
        if existing_row is None:
            raise RuntimeError(f"event_key disappeared during conflict resolution: {key.event_key}")
        return False, _row_to_event_key(existing_row)

    async def insert_canonical_chain_event(
        self,
        key: CanonicalEventKey,
        chain_event: ChainEventModel,
    ) -> tuple[bool, CanonicalEventKey]:
        """Atomically claim `event_keys` and insert `chain_events` if canonical."""
        if key.event_key != chain_event.event_key:
            raise ValueError(
                f"CanonicalEventKey ({key.event_key}) does not match ChainEventModel ({chain_event.event_key})"
            )

        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                existing = self._db.event_keys.get(key.event_key)
                if existing is not None:
                    return False, existing.model_copy(deep=True)
                stored_key = key.model_copy(deep=True)
                self._db.event_keys[key.event_key] = stored_key
                self._db.chain_events[(chain_event.event_key, chain_event.ts_recv)] = (
                    chain_event.model_copy(deep=True)
                )
                return True, stored_key.model_copy(deep=True)

        async with self._db.transaction() as conn:
            inserted_row = await conn.fetchrow(_INSERT_EVENT_KEY_SQL, *_event_key_params(key))
            if inserted_row is None:
                existing_row = await conn.fetchrow(_SELECT_EVENT_KEY_SQL, key.event_key)
                if existing_row is None:
                    raise RuntimeError(f"event_key missing after conflict: {key.event_key}")
                return False, _row_to_event_key(dict(existing_row))

            await conn.execute(
                """
                INSERT INTO chain_events (
                    event_key, signature, slot, tx_index, instruction_index,
                    inner_instruction_index, event_index, program_id, event_type,
                    ts_chain, ts_recv, commitment, ingest_mode, data_quality,
                    availability_ts, process_monotonic_ns, collector_instance_id,
                    boot_id, raw_payload_reference
                ) VALUES (
                    $1, $2, $3, $4, $5,
                    $6, $7, $8, $9,
                    $10, $11, $12, $13, $14,
                    $15, $16, $17,
                    $18, $19
                )
                ON CONFLICT (event_key, ts_recv) DO NOTHING;
                """,
                chain_event.event_key,
                chain_event.signature,
                chain_event.slot,
                chain_event.tx_index,
                chain_event.instruction_index,
                chain_event.inner_instruction_index,
                chain_event.event_index,
                chain_event.program_id,
                chain_event.event_type,
                chain_event.ts_chain,
                chain_event.ts_recv,
                chain_event.commitment.value,
                chain_event.ingest_mode.value,
                chain_event.data_quality.value,
                chain_event.availability_ts,
                chain_event.process_monotonic_ns,
                chain_event.collector_instance_id,
                chain_event.boot_id,
                chain_event.raw_payload_reference,
            )
            return True, _row_to_event_key(dict(inserted_row))

    async def merge_swap_traders(
        self,
        event_key: str,
        *,
        trader: str | None = None,
        trader_api: str | None = None,
    ) -> bool:
        """Merge missing `trader` / `trader_api` onto an existing canonical swap event."""
        return await merge_swap_traders_in_db(
            self._db,
            event_key,
            trader=trader,
            trader_api=trader_api,
        )

    async def get_chain_events_by_signature(self, signature: str) -> list[ChainEventModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = [e.model_copy(deep=True) for e in self._db.chain_events.values() if e.signature == signature]
            items.sort(key=lambda e: e.ts_recv)
            return items

        rows = await self._db.fetch(
            """
            SELECT event_key, signature, slot, tx_index, instruction_index,
                   inner_instruction_index, event_index, program_id, event_type,
                   ts_chain, ts_recv, commitment, ingest_mode, data_quality,
                   availability_ts, process_monotonic_ns, collector_instance_id,
                   boot_id, raw_payload_reference
            FROM chain_events
            WHERE signature = $1
            ORDER BY ts_recv ASC;
            """,
            signature,
        )
        return [_row_to_chain_event(r) for r in rows]
