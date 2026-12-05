"""Transaction-level Solana log & RPC decoder with reorg and truncation flagging."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from data.idl_registry import DECODER_VERSION
from data.instruction_decoder import DecodedAnchorEvent, InstructionDecoder, LogDecodeResult
from data.models import (
    CanonicalEventKey,
    ChainEventModel,
    CommitmentLevel,
    DataQualityEventModel,
    DataQualityFlag,
    IngestMode,
    RawEventModel,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _block_time_to_utc(block_time: int | float | None) -> datetime | None:
    if block_time is None:
        return None
    try:
        ts_val = float(block_time)
    except (TypeError, ValueError):
        return None
    if ts_val <= 0:
        return None
    return datetime.fromtimestamp(ts_val, tz=UTC)


@dataclass(slots=True)
class DecodedTransactionResult:
    """Structured output of decoding one Solana transaction or logsNotification."""

    signature: str
    slot: int | None
    tx_index: int | None
    ts_chain: datetime | None
    ts_chain_source: str | None
    ts_recv: datetime
    commitment: CommitmentLevel
    ingest_mode: IngestMode
    is_error: bool
    log_truncated: bool
    is_reorged: bool
    events: list[DecodedAnchorEvent]
    chain_events: list[ChainEventModel]
    data_quality_events: list[DataQualityEventModel]
    invoked_programs: tuple[str, ...] = ()
    token_decimals_by_mint: dict[str, int] = field(default_factory=dict)
    raw_payload_reference: str = ""
    provider: str = "helius_ws"
    extra: dict[str, Any] = field(default_factory=dict)


class TransactionDecoder:
    """Decodes Solana logsNotification / getTransaction payloads into canonical ChainEvents."""

    def __init__(
        self,
        *,
        instruction_decoder: InstructionDecoder | None = None,
        collector_instance_id: str = "alpha-collector-01",
        boot_id: str = "boot-0",
    ) -> None:
        self._ix_decoder = instruction_decoder or InstructionDecoder()
        self._collector_instance_id = collector_instance_id
        self._boot_id = boot_id
        self._reorged_slots: dict[int, str] = {}

    def mark_slot_reorged(
        self,
        slot: int,
        reason: str = "non_canonical_slot",
        *,
        provider: str = "helius_ws",
        ts_recv: datetime | None = None,
    ) -> DataQualityEventModel:
        """Record a slot as reorganized/non-canonical so events in that slot are flagged."""
        self._reorged_slots[slot] = reason
        if len(self._reorged_slots) > 50_000:
            oldest = sorted(self._reorged_slots)[:10_000]
            for s in oldest:
                self._reorged_slots.pop(s, None)
        return DataQualityEventModel(
            event_type="SLOT_REORGED",
            severity="WARN",
            provider=provider,
            mint=None,
            slot=slot,
            ts_recv=ts_recv or _utc_now(),
            details={"reason": reason},
        )

    def is_slot_reorged(self, slot: int | None) -> bool:
        """Return True if `slot` has been marked non-canonical/reorged."""
        return slot is not None and slot in self._reorged_slots

    def flag_reorged_chain_events(
        self,
        chain_events: Sequence[ChainEventModel],
    ) -> list[ChainEventModel]:
        """Return updated ChainEventModels flagging any belonging to reorged slots."""
        out: list[ChainEventModel] = []
        for ev in chain_events:
            if self.is_slot_reorged(ev.slot) and ev.data_quality != DataQualityFlag.SLOT_REORGED:
                out.append(ev.model_copy(update={"data_quality": DataQualityFlag.SLOT_REORGED}))
            else:
                out.append(ev)
        return out

    def decode_logs_payload(
        self,
        *,
        signature: str,
        logs: Sequence[str] | None,
        slot: int | None = None,
        tx_index: int | None = None,
        block_time: int | float | None = None,
        err: Any = None,
        ts_recv: datetime | None = None,
        commitment: CommitmentLevel = CommitmentLevel.CONFIRMED,
        ingest_mode: IngestMode = IngestMode.LIVE,
        provider: str = "helius_ws",
        raw_payload_reference: str = "",
        token_decimals_by_mint: dict[str, int] | None = None,
    ) -> DecodedTransactionResult:
        """Decode transaction logs and construct canonical ChainEventModels & DQ alerts."""
        recv_dt = ts_recv or _utc_now()
        mono_ns = time.monotonic_ns()
        log_res: LogDecodeResult = self._ix_decoder.decode_logs(logs)
        is_reorged = self.is_slot_reorged(slot)
        is_error = err is not None

        # Determine ts_chain from block_time or Anchor event timestamp ONLY; never ts_recv!
        block_dt = _block_time_to_utc(block_time)
        tx_ts_chain = block_dt
        tx_ts_source: str | None = "block_time" if block_dt is not None else None
        if tx_ts_chain is None:
            for ev in log_res.events:
                if ev.ts_chain is not None:
                    tx_ts_chain = ev.ts_chain
                    tx_ts_source = ev.ts_chain_source
                    break

        dq_events: list[DataQualityEventModel] = []
        if log_res.log_truncated:
            dq_events.append(
                DataQualityEventModel(
                    event_type="LOG_TRUNCATED",
                    severity="WARN",
                    provider=provider,
                    mint=None,
                    slot=slot,
                    ts_recv=recv_dt,
                    details={"signature": signature},
                )
            )
        if is_reorged:
            dq_events.append(
                DataQualityEventModel(
                    event_type="SLOT_REORGED",
                    severity="WARN",
                    provider=provider,
                    mint=None,
                    slot=slot,
                    ts_recv=recv_dt,
                    details={"signature": signature, "reason": self._reorged_slots.get(slot or -1, "")},
                )
            )

        chain_events: list[ChainEventModel] = []
        availability_ts = None if ingest_mode == IngestMode.BACKFILL else recv_dt

        for ev in log_res.events:
            ev_ts_chain = ev.ts_chain if ev.ts_chain is not None else block_dt
            ev_quality = ev.data_quality
            if is_reorged:
                ev_quality = DataQualityFlag.SLOT_REORGED
            elif log_res.log_truncated and ev_quality == DataQualityFlag.CLEAN:
                ev_quality = DataQualityFlag.LOG_TRUNCATED
            elif ingest_mode == IngestMode.MOCK and ev_quality == DataQualityFlag.CLEAN:
                ev_quality = DataQualityFlag.MOCK_SYNTHETIC

            if ev.instruction_type == "UNKNOWN_INSTRUCTION":
                dq_events.append(
                    DataQualityEventModel(
                        event_type="UNKNOWN_INSTRUCTION",
                        severity="WARN",
                        provider=provider,
                        mint=ev.mint,
                        slot=slot,
                        ts_recv=recv_dt,
                        details={
                            "signature": signature,
                            "program_id": ev.program_id,
                            "discriminator_hex": ev.discriminator_hex,
                            "raw_payload_b64": ev.raw_payload_b64,
                            "extra": ev.extra,
                        },
                    )
                )

            key = CanonicalEventKey.build(
                signature=signature,
                instruction_index=ev.instruction_index,
                inner_instruction_index=ev.inner_instruction_index,
                event_index=ev.event_index,
                first_seen_at=recv_dt,
                first_provider=provider,
            )
            chain_events.append(
                ChainEventModel(
                    event_key=key.event_key,
                    signature=signature,
                    slot=slot,
                    tx_index=tx_index,
                    instruction_index=ev.instruction_index,
                    inner_instruction_index=ev.inner_instruction_index,
                    event_index=ev.event_index,
                    program_id=ev.program_id,
                    event_type=ev.instruction_type,
                    ts_chain=ev_ts_chain,
                    ts_recv=recv_dt,
                    commitment=commitment,
                    ingest_mode=ingest_mode,
                    data_quality=ev_quality,
                    availability_ts=availability_ts,
                    process_monotonic_ns=mono_ns,
                    collector_instance_id=self._collector_instance_id,
                    boot_id=self._boot_id,
                    raw_payload_reference=raw_payload_reference or f"raw:{provider}:{signature}",
                )
            )

        return DecodedTransactionResult(
            signature=signature,
            slot=slot,
            tx_index=tx_index,
            ts_chain=tx_ts_chain,
            ts_chain_source=tx_ts_source,
            ts_recv=recv_dt,
            commitment=commitment,
            ingest_mode=ingest_mode,
            is_error=is_error,
            log_truncated=log_res.log_truncated,
            is_reorged=is_reorged,
            events=log_res.events,
            chain_events=chain_events,
            data_quality_events=dq_events,
            invoked_programs=log_res.invoked_programs,
            token_decimals_by_mint=token_decimals_by_mint or {},
            raw_payload_reference=raw_payload_reference or f"raw:{provider}:{signature}",
            provider=provider,
            extra={"decoder_version": DECODER_VERSION},
        )

    def decode_rpc_transaction(
        self,
        tx_result: Mapping[str, Any],
        *,
        signature: str | None = None,
        ts_recv: datetime | None = None,
        commitment: CommitmentLevel = CommitmentLevel.CONFIRMED,
        ingest_mode: IngestMode = IngestMode.BACKFILL,
        provider: str = "solana_rpc",
        raw_payload_reference: str = "",
    ) -> DecodedTransactionResult:
        """Decode a full `getTransaction` JSON-RPC result object."""
        meta = tx_result.get("meta") or {}
        transaction = tx_result.get("transaction") or {}
        sigs = transaction.get("signatures") or []
        sig = signature or (sigs[0] if sigs else "")
        slot_val = tx_result.get("slot")
        slot = int(slot_val) if slot_val is not None else None
        logs = meta.get("logMessages") or []
        block_time = tx_result.get("blockTime")

        decimals_by_mint: dict[str, int] = {}
        for bal in (meta.get("preTokenBalances") or []) + (meta.get("postTokenBalances") or []):
            mint = bal.get("mint")
            dec = (bal.get("uiTokenAmount") or {}).get("decimals")
            if mint and isinstance(dec, int):
                decimals_by_mint[str(mint)] = dec

        return self.decode_logs_payload(
            signature=sig,
            logs=logs,
            slot=slot,
            block_time=block_time,
            err=meta.get("err"),
            ts_recv=ts_recv,
            commitment=commitment,
            ingest_mode=ingest_mode,
            provider=provider,
            raw_payload_reference=raw_payload_reference,
            token_decimals_by_mint=decimals_by_mint,
        )

    def decode_raw_event(self, raw_event: RawEventModel) -> DecodedTransactionResult:
        """Decode a stored `RawEventModel` from Helius WS, LaserStream, or RPC backfill."""
        payload = raw_event.payload
        # Support logsNotification shape: {"params": {"result": {"context": {"slot": ...}, "value": {"signature": ..., "logs": ..., "err": ...}}}}
        # Or flat shape: {"signature": ..., "logs": ..., "slot": ..., "err": ...}
        # Or getTransaction shape: {"transaction": ..., "meta": ..., "slot": ..., "blockTime": ...}
        if "meta" in payload and "transaction" in payload:
            return self.decode_rpc_transaction(
                payload,
                signature=raw_event.signature,
                ts_recv=raw_event.ts_recv,
                commitment=raw_event.commitment,
                ingest_mode=raw_event.ingest_mode,
                provider=raw_event.provider,
                raw_payload_reference=raw_event.id,
            )

        params = payload.get("params") if isinstance(payload.get("params"), Mapping) else None
        if params is not None:
            result = params.get("result") or {}
            ctx = result.get("context") or {}
            val = result.get("value") or {}
            logs = val.get("logs") or []
            sig = val.get("signature") or raw_event.signature or ""
            slot = ctx.get("slot", raw_event.slot)
            err = val.get("err")
            block_time = val.get("blockTime")
        else:
            logs = payload.get("logs") or []
            sig = payload.get("signature") or raw_event.signature or ""
            slot = payload.get("slot", raw_event.slot)
            err = payload.get("err")
            block_time = payload.get("blockTime")

        return self.decode_logs_payload(
            signature=str(sig),
            logs=logs,
            slot=int(slot) if slot is not None else None,
            tx_index=payload.get("tx_index"),
            block_time=block_time,
            err=err,
            ts_recv=raw_event.ts_recv,
            commitment=raw_event.commitment,
            ingest_mode=raw_event.ingest_mode,
            provider=raw_event.provider,
            raw_payload_reference=raw_event.id,
        )
