"""Durable segmented JSONL event spool, ack ledger, and async PostgreSQL flush worker (Section 9)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import logging
import os
import re
import shutil
import threading
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from config.settings import BufferConfig, mask_sensitive_text
from data.models import DataQualityEventModel
from infrastructure.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError
from infrastructure.retry_manager import RetryManager

if not DataQualityEventModel.__pydantic_complete__:
    DataQualityEventModel.model_rebuild(_types_namespace={"Literal": Literal})

logger = logging.getLogger(__name__)

_SEGMENT_PATTERN = re.compile(r"^spool_(\d{6})\.jsonl$")


class SpoolCapacityExceededError(RuntimeError):
    """Raised (Fail Closed) when spool directory or free disk limits are exceeded."""


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        if obj.tzinfo is None:
            return obj.replace(tzinfo=UTC).isoformat()
        return obj.astimezone(UTC).isoformat()
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _normalize_payload(payload: dict[str, Any] | BaseModel) -> dict[str, Any]:
    raw_dict = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else dict(payload)
    # Round-trip through JSON so canonical sha256 matches on-disk readback byte-for-byte.
    serialized = json.dumps(raw_dict, default=_json_default, ensure_ascii=False)
    loaded = json.loads(serialized)
    if not isinstance(loaded, dict):
        raise ValueError("Spooled payload must serialize to a JSON object.")
    return loaded


def compute_record_sha256(
    *,
    spool_seq_id: int,
    enqueued_at_utc: str,
    event_kind: str,
    payload: dict[str, Any],
) -> str:
    """Compute SHA-256 hex digest over canonical JSON bytes of a spool record body."""
    body = {
        "spool_seq_id": spool_seq_id,
        "enqueued_at_utc": enqueued_at_utc,
        "event_kind": event_kind,
        "payload": payload,
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(canonical).hexdigest()


class SpooledRecord(BaseModel):
    """Single immutable record persisted in a segmented JSONL spool file."""

    model_config = ConfigDict(extra="forbid")

    spool_seq_id: int
    enqueued_at_utc: str
    event_kind: str
    payload: dict[str, Any]
    sha256: str

    def verify_checksum(self) -> bool:
        expected = compute_record_sha256(
            spool_seq_id=self.spool_seq_id,
            enqueued_at_utc=self.enqueued_at_utc,
            event_kind=self.event_kind,
            payload=self.payload,
        )
        return hmac.compare_digest(expected, self.sha256)


class DurableEventBuffer:
    """Append-only segmented JSONL spool with explicit ack ledger and disk-space protection."""

    def __init__(
        self,
        config: BufferConfig | None = None,
        *,
        spool_dir: Path | str | None = None,
        max_spool_disk_mb: float | None = None,
        min_free_disk_mb: float | None = None,
        segment_max_mb: float | None = None,
        fsync_every_n: int | None = None,
        on_corrupt: Callable[[DataQualityEventModel], Any] | None = None,
    ) -> None:
        cfg = config or BufferConfig()
        self.spool_dir = Path(spool_dir) if spool_dir is not None else cfg.spool_dir
        self.max_spool_disk_mb = float(
            max_spool_disk_mb if max_spool_disk_mb is not None else cfg.max_spool_disk_mb
        )
        self.min_free_disk_mb = float(
            min_free_disk_mb if min_free_disk_mb is not None else cfg.min_free_disk_mb
        )
        self.segment_max_mb = float(
            segment_max_mb if segment_max_mb is not None else cfg.segment_max_mb
        )
        self.fsync_every_n = int(fsync_every_n if fsync_every_n is not None else cfg.fsync_every_n)
        if self.max_spool_disk_mb <= 0.0:
            raise ValueError("max_spool_disk_mb must be > 0")
        if self.min_free_disk_mb < 0.0:
            raise ValueError("min_free_disk_mb must be >= 0")
        if self.segment_max_mb <= 0.0:
            raise ValueError("segment_max_mb must be > 0")
        if self.fsync_every_n < 1:
            raise ValueError("fsync_every_n must be >= 1")

        self.on_corrupt = on_corrupt
        self.ack_ledger_path = self.spool_dir / "spool.ack.jsonl"
        self.corrupt_events: list[DataQualityEventModel] = []

        self._lock = threading.RLock()
        self._acked_ids: set[int] = set()
        self._next_seq_id: int = 1
        self._active_segment_idx: int = 1
        self._writes_since_fsync: int = 0

        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self._load_existing_state()

    def _segment_path(self, index: int) -> Path:
        return self.spool_dir / f"spool_{index:06d}.jsonl"

    def _list_segments(self) -> list[tuple[int, Path]]:
        segments: list[tuple[int, Path]] = []
        if not self.spool_dir.exists():
            return segments
        for entry in self.spool_dir.iterdir():
            if not entry.is_file():
                continue
            match = _SEGMENT_PATTERN.match(entry.name)
            if match:
                segments.append((int(match.group(1)), entry))
        segments.sort(key=lambda pair: pair[0])
        return segments

    def _emit_corrupt(
        self,
        *,
        file_name: str,
        line_number: int,
        reason: str,
        spool_seq_id: int | None = None,
        extra_cb: Callable[[DataQualityEventModel], Any] | None = None,
        corrupt_out: list[DataQualityEventModel] | None = None,
    ) -> DataQualityEventModel:
        event = DataQualityEventModel(
            event_type="CORRUPT_SPOOL_RECORD",
            severity="ERROR",
            provider="durable_spool",
            ts_recv=datetime.now(UTC),
            details={
                "file": file_name,
                "line_number": line_number,
                "reason": reason,
                "spool_seq_id": spool_seq_id,
            },
        )
        self.corrupt_events.append(event)
        if corrupt_out is not None:
            corrupt_out.append(event)
        for cb in (self.on_corrupt, extra_cb):
            if cb is not None:
                cb(event)
        logger.error(
            "Corrupt spool record in %s line %d (%s, seq=%s)",
            file_name,
            line_number,
            reason,
            spool_seq_id,
        )
        return event

    def _load_ack_ledger(self) -> int:
        max_acked = 0
        self._acked_ids.clear()
        if not self.ack_ledger_path.exists():
            return 0
        with self.ack_ledger_path.open("r", encoding="utf-8") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    ids = obj.get("spool_seq_ids") if isinstance(obj, dict) else None
                    if not isinstance(ids, list):
                        raise ValueError("spool_seq_ids must be a list")
                    for seq in ids:
                        if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 1:
                            self._acked_ids.add(seq)
                            if seq > max_acked:
                                max_acked = seq
                except (json.JSONDecodeError, ValueError, TypeError):
                    self._emit_corrupt(
                        file_name=self.ack_ledger_path.name,
                        line_number=line_no,
                        reason="corrupt_ack_ledger_line",
                    )
        return max_acked

    def _load_existing_state(self) -> None:
        max_seq = self._load_ack_ledger()
        segments = self._list_segments()
        if not segments:
            self._active_segment_idx = 1
            self._next_seq_id = max_seq + 1
            return

        for _, seg_path in segments:
            with seg_path.open("r", encoding="utf-8") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            seq = obj.get("spool_seq_id")
                            if isinstance(seq, int) and not isinstance(seq, bool) and seq > max_seq:
                                max_seq = seq
                    except json.JSONDecodeError:
                        continue

        last_idx, last_path = segments[-1]
        max_bytes = max(1, int(self.segment_max_mb * 1024 * 1024))
        if last_path.stat().st_size >= max_bytes:
            self._active_segment_idx = last_idx + 1
        else:
            self._active_segment_idx = last_idx
        self._next_seq_id = max_seq + 1

    def total_spool_bytes(self) -> int:
        """Return total bytes currently occupied by files inside `spool_dir`."""
        total = 0
        if not self.spool_dir.exists():
            return 0
        for entry in self.spool_dir.iterdir():
            if entry.is_file():
                total += entry.stat().st_size
        return total

    def _check_disk_limits(self, incoming_bytes: int) -> None:
        usage = shutil.disk_usage(self.spool_dir)
        free_mb = usage.free / (1024 * 1024)
        if free_mb < self.min_free_disk_mb:
            raise SpoolCapacityExceededError(
                f"Free disk {free_mb:.2f} MB below min_free_disk_mb={self.min_free_disk_mb:.2f} MB"
            )
        current_bytes = self.total_spool_bytes()
        max_spool_bytes = int(self.max_spool_disk_mb * 1024 * 1024)
        if current_bytes + incoming_bytes > max_spool_bytes:
            raise SpoolCapacityExceededError(
                f"Spool usage {(current_bytes + incoming_bytes) / (1024 * 1024):.2f} MB "
                f"exceeds max_spool_disk_mb={self.max_spool_disk_mb:.2f} MB"
            )

    def append(
        self,
        event_kind: str,
        payload: dict[str, Any] | BaseModel,
        *,
        event_id: str | None = None,
        force_fsync: bool = False,
    ) -> SpooledRecord:
        """Durably append one event record to the segmented JSONL spool."""
        normalized_payload = _normalize_payload(payload)
        if event_id is not None and "event_id" not in normalized_payload:
            normalized_payload["event_id"] = event_id

        with self._lock:
            seq_id = self._next_seq_id
            enqueued_at = datetime.now(UTC).isoformat()
            checksum = compute_record_sha256(
                spool_seq_id=seq_id,
                enqueued_at_utc=enqueued_at,
                event_kind=event_kind,
                payload=normalized_payload,
            )
            record = SpooledRecord(
                spool_seq_id=seq_id,
                enqueued_at_utc=enqueued_at,
                event_kind=event_kind,
                payload=normalized_payload,
                sha256=checksum,
            )
            line_text = json.dumps(record.model_dump(), ensure_ascii=False, separators=(",", ":")) + "\n"
            line_bytes = line_text.encode("utf-8")

            self._check_disk_limits(len(line_bytes))

            seg_max_bytes = max(1, int(self.segment_max_mb * 1024 * 1024))
            seg_path = self._segment_path(self._active_segment_idx)
            if seg_path.exists() and seg_path.stat().st_size > 0:
                if seg_path.stat().st_size + len(line_bytes) > seg_max_bytes:
                    self._active_segment_idx += 1
                    seg_path = self._segment_path(self._active_segment_idx)

            with seg_path.open("ab") as fh:
                fh.write(line_bytes)
                fh.flush()
                self._writes_since_fsync += 1
                if force_fsync or self._writes_since_fsync >= self.fsync_every_n:
                    os.fsync(fh.fileno())
                    self._writes_since_fsync = 0

            self._next_seq_id += 1
            return record

    def _scan_segment(
        self,
        seg_path: Path,
        *,
        on_corrupt: Callable[[DataQualityEventModel], Any] | None = None,
        corrupt_out: list[DataQualityEventModel] | None = None,
    ) -> tuple[list[SpooledRecord], int]:
        valid_records: list[SpooledRecord] = []
        corrupt_count = 0
        with seg_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        raise ValueError("Record line is not a JSON object")
                    record = SpooledRecord.model_validate(obj)
                except Exception as exc:
                    corrupt_count += 1
                    self._emit_corrupt(
                        file_name=seg_path.name,
                        line_number=line_no,
                        reason=f"malformed_record:{type(exc).__name__}",
                        extra_cb=on_corrupt,
                        corrupt_out=corrupt_out,
                    )
                    continue

                if not record.verify_checksum():
                    corrupt_count += 1
                    self._emit_corrupt(
                        file_name=seg_path.name,
                        line_number=line_no,
                        reason="checksum_mismatch",
                        spool_seq_id=record.spool_seq_id,
                        extra_cb=on_corrupt,
                        corrupt_out=corrupt_out,
                    )
                    continue

                valid_records.append(record)
        return valid_records, corrupt_count

    def replay_unacknowledged(
        self,
        *,
        on_corrupt: Callable[[DataQualityEventModel], Any] | None = None,
        corrupt_out: list[DataQualityEventModel] | None = None,
    ) -> list[SpooledRecord]:
        """Recover all unacknowledged valid records in exact `spool_seq_id` order."""
        with self._lock:
            self._load_ack_ledger()
            unacked: list[SpooledRecord] = []
            for _, seg_path in self._list_segments():
                records, _ = self._scan_segment(
                    seg_path,
                    on_corrupt=on_corrupt,
                    corrupt_out=corrupt_out,
                )
                for rec in records:
                    if rec.spool_seq_id not in self._acked_ids:
                        unacked.append(rec)
            unacked.sort(key=lambda r: r.spool_seq_id)
            return unacked

    def recover_unacknowledged(self) -> tuple[list[SpooledRecord], list[DataQualityEventModel]]:
        """Return `(unacknowledged_records, corrupt_events)` from a recovery scan."""
        corrupt_found: list[DataQualityEventModel] = []
        records = self.replay_unacknowledged(corrupt_out=corrupt_found)
        return records, corrupt_found

    def acknowledge(self, spool_seq_ids: Iterable[int]) -> int:
        """Record PostgreSQL-confirmed `spool_seq_id`s in the durable ack ledger."""
        unique_new: list[int] = []
        with self._lock:
            seen: set[int] = set()
            for seq_id in spool_seq_ids:
                if seq_id not in self._acked_ids and seq_id not in seen:
                    seen.add(seq_id)
                    unique_new.append(seq_id)
            if not unique_new:
                return 0
            entry = {
                "spool_seq_ids": unique_new,
                "acked_at_utc": datetime.now(UTC).isoformat(),
            }
            line = json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n"
            with self.ack_ledger_path.open("ab") as fh:
                fh.write(line.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            self._acked_ids.update(unique_new)
            return len(unique_new)

    def compact_acknowledged(self) -> list[Path]:
        """Remove ONLY segments whose valid records are 100% acknowledged and free of corruption."""
        removed: list[Path] = []
        with self._lock:
            self._load_ack_ledger()
            segments = self._list_segments()
            for seg_idx, seg_path in segments:
                records, corrupt_count = self._scan_segment(seg_path)
                if corrupt_count > 0:
                    continue
                if any(rec.spool_seq_id not in self._acked_ids for rec in records):
                    continue
                if not records and seg_idx == self._active_segment_idx:
                    continue
                if seg_idx == self._active_segment_idx:
                    self._active_segment_idx += 1
                seg_path.unlink(missing_ok=True)
                removed.append(seg_path)
            return removed

    def is_acknowledged(self, spool_seq_id: int) -> bool:
        with self._lock:
            return spool_seq_id in self._acked_ids

    def stats(self) -> dict[str, Any]:
        with self._lock:
            segments = self._list_segments()
            unacked = self.replay_unacknowledged()
            return {
                "spool_dir": str(self.spool_dir),
                "segment_count": len(segments),
                "total_spool_bytes": self.total_spool_bytes(),
                "acked_count": len(self._acked_ids),
                "unacknowledged_count": len(unacked),
                "next_seq_id": self._next_seq_id,
                "corrupt_event_count": len(self.corrupt_events),
            }


class AsyncSpoolFlushWorker:
    """Async background/batch worker draining spooled records to PostgreSQL with retry & breaker."""

    def __init__(
        self,
        buffer: DurableEventBuffer,
        persist_batch_fn: Callable[
            [list[SpooledRecord]],
            Awaitable[Sequence[int] | None] | Sequence[int] | None,
        ],
        *,
        batch_size: int = 100,
        flush_interval_s: float = 0.5,
        retry_manager: RetryManager | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        on_error: Callable[[Exception], Any] | None = None,
        compact_every_n_flushes: int = 0,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if flush_interval_s <= 0.0:
            raise ValueError("flush_interval_s must be > 0")
        self.buffer = buffer
        self.persist_batch_fn = persist_batch_fn
        self.batch_size = batch_size
        self.flush_interval_s = flush_interval_s
        self.retry_manager = retry_manager
        self.circuit_breaker = circuit_breaker
        self.on_error = on_error
        self.compact_every_n_flushes = compact_every_n_flushes

        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._flush_counter = 0

    async def _call_persist(self, batch: list[SpooledRecord]) -> Sequence[int] | None:
        async def _invoke() -> Sequence[int] | None:
            res = self.persist_batch_fn(batch)
            if inspect.isawaitable(res):
                return await res
            return res

        async def _guarded() -> Sequence[int] | None:
            if self.circuit_breaker is not None:
                return await self.circuit_breaker.call(_invoke)
            return await _invoke()

        if self.retry_manager is not None:
            return await self.retry_manager.execute(
                _guarded,
                operation="spool_persist_batch",
                provider="postgres",
                non_retryable_exceptions=(CircuitBreakerOpenError,),
            )
        return await _guarded()

    async def flush_once(self) -> int:
        """Persist and acknowledge up to `batch_size` unacknowledged records."""
        unacked = self.buffer.replay_unacknowledged()
        if not unacked:
            return 0
        batch = unacked[: self.batch_size]
        ack_result = await self._call_persist(batch)
        ack_ids = list(ack_result) if ack_result is not None else [r.spool_seq_id for r in batch]
        acked_count = self.buffer.acknowledge(ack_ids)
        self._flush_counter += 1
        if (
            self.compact_every_n_flushes > 0
            and self._flush_counter % self.compact_every_n_flushes == 0
        ):
            self.buffer.compact_acknowledged()
        return acked_count

    async def drain(self) -> int:
        """Flush all currently unacknowledged records in sequential batches."""
        total_acked = 0
        while True:
            unacked = self.buffer.replay_unacknowledged()
            if not unacked:
                break
            batch = unacked[: self.batch_size]
            ack_result = await self._call_persist(batch)
            ack_ids = list(ack_result) if ack_result is not None else [r.spool_seq_id for r in batch]
            acked = self.buffer.acknowledge(ack_ids)
            total_acked += acked
            self._flush_counter += 1
            if (
                self.compact_every_n_flushes > 0
                and self._flush_counter % self.compact_every_n_flushes == 0
            ):
                self.buffer.compact_acknowledged()
            if acked == 0:
                break
        return total_acked

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.drain()
            except Exception as exc:
                logger.warning(
                    "AsyncSpoolFlushWorker batch failed (spool preserved): %s",
                    mask_sensitive_text(str(exc)),
                )
                if self.on_error is not None:
                    res = self.on_error(exc)
                    if inspect.isawaitable(res):
                        await res
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.flush_interval_s)
            except TimeoutError:
                continue

    def start(self) -> asyncio.Task[None]:
        """Start the background flush loop task."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="spool_flush_worker")
        return self._task

    async def stop(self, *, drain_remaining: bool = True) -> int:
        """Stop the background worker and optionally drain remaining unacknowledged records."""
        self._stop_event.set()
        if self._task is not None:
            await self._task
            self._task = None
        if drain_remaining:
            return await self.drain()
        return 0
