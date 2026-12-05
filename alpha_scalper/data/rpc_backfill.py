"""Throttled Solana RPC gap backfill (`getSignaturesForAddress` + `getTransaction`).

Strictly obeys `SOLANA_RPC_CONFIG.backfill_max_rps_budget`, `max_signatures_per_gap`,
and `max_slot_span_per_gap`. Never logs `SOLANA_RPC` API keys, and ensures all
recovered events carry `IngestMode.BACKFILL` with `availability_ts=None`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import aiohttp

from config.settings import HeliusConfig, SolanaRpcConfig, mask_sensitive_text
from data.idl_registry import DECODER_VERSION
from data.models import (
    ChainEventModel,
    CommitmentLevel,
    CoverageGapModel,
    DataQualityEventModel,
    DataQualityFlag,
    IngestMode,
    RawEventModel,
)
from data.transaction_decoder import DecodedTransactionResult, TransactionDecoder

RpcCallFn = Callable[[str, list[Any]], Awaitable[Any]]


class AsyncRateLimiter:
    """Strict RPS token-spacing limiter protecting shared Helius/Solana RPC quotas."""

    def __init__(self, max_rps: float, clock: Callable[[], float] | None = None) -> None:
        self.max_rps = max(0.05, float(max_rps))
        self.min_interval = 1.0 / self.max_rps
        self._clock = clock or time.monotonic
        self._next_allowed = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = self._clock()
            if now < self._next_allowed:
                await asyncio.sleep(self._next_allowed - now)
                now = self._clock()
            self._next_allowed = max(now, self._next_allowed) + self.min_interval


@dataclass(slots=True)
class BackfillResult:
    """Result of backfilling a detected slot/signature gap."""

    gap: CoverageGapModel
    raw_events: list[RawEventModel] = field(default_factory=list)
    decoded_transactions: list[DecodedTransactionResult] = field(default_factory=list)
    chain_events: list[ChainEventModel] = field(default_factory=list)
    data_quality_events: list[DataQualityEventModel] = field(default_factory=list)
    signatures_scanned: int = 0
    transactions_fetched: int = 0
    truncated_by_budget: bool = False


class RpcBackfill:
    """Backfills missing transactions via `getSignaturesForAddress` and `getTransaction`."""

    PROVIDER_NAME = "solana_rpc_backfill"

    def __init__(
        self,
        helius_config: HeliusConfig | None = None,
        rpc_config: SolanaRpcConfig | None = None,
        *,
        decoder: TransactionDecoder | None = None,
        rpc_caller: RpcCallFn | None = None,
        collector_instance_id: str = "alpha-collector-01",
    ) -> None:
        self.helius_config = helius_config or HeliusConfig()
        self.rpc_config = rpc_config or SolanaRpcConfig()
        self.decoder = decoder or TransactionDecoder(collector_instance_id=collector_instance_id)
        self._rpc_caller = rpc_caller
        self.collector_instance_id = collector_instance_id
        self.rate_limiter = AsyncRateLimiter(self.rpc_config.backfill_max_rps_budget)

    def masked_rpc_host(self) -> str:
        raw = self.helius_config.solana_rpc.get_secret_value().strip()
        if not raw:
            return "<unset>"
        return urllib.parse.urlsplit(raw).hostname or mask_sensitive_text(raw)

    async def _default_rpc_call(self, method: str, params: list[Any]) -> Any:
        url = self.helius_config.solana_rpc.get_secret_value().strip()
        if not url:
            raise ValueError("SOLANA_RPC is empty; cannot execute live RPC backfill.")
        timeout = aiohttp.ClientTimeout(total=self.rpc_config.request_timeout_s)
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"RPC HTTP {resp.status} from {self.masked_rpc_host()}")
                data = await resp.json()
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(f"RPC error: {mask_sensitive_text(str(data['error']))}")
        return data.get("result") if isinstance(data, dict) else None

    async def _call_rpc(self, method: str, params: list[Any]) -> Any:
        await self.rate_limiter.acquire()
        if self._rpc_caller is not None:
            return await self._rpc_caller(method, params)
        return await self._default_rpc_call(method, params)

    async def backfill_address_gap(
        self,
        address: str,
        *,
        gap_id: str,
        provider: str = "helius_ws",
        start_slot: int | None = None,
        end_slot: int | None = None,
        before_signature: str | None = None,
        until_signature: str | None = None,
        detected_at: datetime | None = None,
        commitment: CommitmentLevel = CommitmentLevel.CONFIRMED,
    ) -> BackfillResult:
        """Recover missed transactions for `address` within slot/signature caps."""
        det_dt = detected_at or datetime.now(UTC)

        if (
            start_slot is not None
            and end_slot is not None
            and (end_slot - start_slot) > self.rpc_config.max_slot_span_per_gap
        ):
            gap = CoverageGapModel(
                gap_id=gap_id,
                provider=provider,
                start_slot=start_slot,
                end_slot=end_slot,
                detected_at=det_dt,
                recovery_status="UNRECOVERABLE",
                recovered_at=None,
                details={
                    "reason": "slot_span_exceeds_max_slot_span_per_gap",
                    "span": end_slot - start_slot,
                    "max_slot_span_per_gap": self.rpc_config.max_slot_span_per_gap,
                },
            )
            return BackfillResult(gap=gap, truncated_by_budget=True)

        max_sigs = self.rpc_config.max_signatures_per_gap
        collected_sigs: list[dict[str, Any]] = []
        cursor = before_signature
        truncated_by_budget = False

        try:
            while len(collected_sigs) < max_sigs:
                page_limit = min(1000, max_sigs - len(collected_sigs))
                opts: dict[str, Any] = {
                    "limit": page_limit,
                    "commitment": commitment.value,
                }
                if cursor:
                    opts["before"] = cursor
                if until_signature:
                    opts["until"] = until_signature

                page = await self._call_rpc("getSignaturesForAddress", [address, opts])
                if not page:
                    break

                reached_lower_bound = False
                for entry in page:
                    sig_slot = entry.get("slot")
                    if end_slot is not None and sig_slot is not None and sig_slot > end_slot:
                        continue
                    if start_slot is not None and sig_slot is not None and sig_slot < start_slot:
                        reached_lower_bound = True
                        break
                    collected_sigs.append(entry)
                    if len(collected_sigs) >= max_sigs:
                        truncated_by_budget = True
                        break

                if reached_lower_bound or len(page) < page_limit or len(collected_sigs) >= max_sigs:
                    break
                cursor = page[-1].get("signature")
                if not cursor:
                    break
        except Exception as exc:
            gap = CoverageGapModel(
                gap_id=gap_id,
                provider=provider,
                start_slot=start_slot,
                end_slot=end_slot,
                detected_at=det_dt,
                recovery_status="UNRECOVERABLE",
                recovered_at=None,
                details={"error": mask_sensitive_text(f"{type(exc).__name__}: {exc}")},
            )
            return BackfillResult(gap=gap)

        raw_events: list[RawEventModel] = []
        decoded_txs: list[DecodedTransactionResult] = []
        chain_events: list[ChainEventModel] = []
        dq_events: list[DataQualityEventModel] = []
        tx_fetch_failures = 0

        for idx, sig_info in enumerate(collected_sigs):
            sig = str(sig_info.get("signature") or "")
            if not sig:
                continue
            try:
                tx_obj = await self._call_rpc(
                    "getTransaction",
                    [
                        sig,
                        {
                            "encoding": "json",
                            "maxSupportedTransactionVersion": 0,
                            "commitment": commitment.value,
                        },
                    ],
                )
            except Exception as exc:
                tx_fetch_failures += 1
                dq_events.append(
                    DataQualityEventModel(
                        event_type="BACKFILL_TX_FETCH_FAILED",
                        severity="WARN",
                        provider=self.PROVIDER_NAME,
                        slot=sig_info.get("slot"),
                        ts_recv=datetime.now(UTC),
                        details={"signature": sig, "error": mask_sensitive_text(str(exc))},
                    )
                )
                continue

            if not isinstance(tx_obj, dict):
                tx_fetch_failures += 1
                continue

            recv_dt = datetime.now(UTC)
            payload_text = json.dumps(tx_obj, sort_keys=True)
            payload_hash = hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
            tx_slot = tx_obj.get("slot", sig_info.get("slot"))
            raw_id = f"rpc-bf-{gap_id}-{idx}-{payload_hash[:10]}"

            raw_ev = RawEventModel(
                id=raw_id,
                provider=self.PROVIDER_NAME,
                provider_message_id=sig,
                event_type="getTransaction",
                payload=tx_obj,
                payload_hash=payload_hash,
                ts_recv=recv_dt,
                ts_published=None,
                slot=int(tx_slot) if tx_slot is not None else None,
                signature=sig,
                commitment=commitment,
                ingest_mode=IngestMode.BACKFILL,
                collector_instance_id=self.collector_instance_id,
                decoder_version=DECODER_VERSION,
                created_at=recv_dt,
            )
            raw_events.append(raw_ev)

            dec_tx = self.decoder.decode_rpc_transaction(
                tx_obj,
                signature=sig,
                ts_recv=recv_dt,
                commitment=commitment,
                ingest_mode=IngestMode.BACKFILL,
                provider=self.PROVIDER_NAME,
                raw_payload_reference=raw_id,
            )
            # Mark clean recovered events with GAP_RECOVERED if appropriate while keeping availability_ts=None
            patched_chain: list[ChainEventModel] = []
            for cev in dec_tx.chain_events:
                if cev.data_quality == DataQualityFlag.CLEAN:
                    patched_chain.append(
                        cev.model_copy(update={"data_quality": DataQualityFlag.GAP_RECOVERED})
                    )
                else:
                    patched_chain.append(cev)
            dec_tx.chain_events = patched_chain
            decoded_txs.append(dec_tx)
            chain_events.extend(patched_chain)
            dq_events.extend(dec_tx.data_quality_events)

        status: Literal["GAP_DETECTED", "RECOVERED", "PARTIAL", "UNRECOVERABLE"]
        if len(collected_sigs) == 0 and tx_fetch_failures == 0:
            status = "RECOVERED"
        elif tx_fetch_failures == 0 and not truncated_by_budget:
            status = "RECOVERED"
        elif len(raw_events) > 0:
            status = "PARTIAL"
        else:
            status = "UNRECOVERABLE"

        gap = CoverageGapModel(
            gap_id=gap_id,
            provider=provider,
            start_slot=start_slot,
            end_slot=end_slot,
            detected_at=det_dt,
            recovery_status=status,
            recovered_at=datetime.now(UTC) if status in ("RECOVERED", "PARTIAL") else None,
            details={
                "address": address,
                "signatures_scanned": len(collected_sigs),
                "transactions_fetched": len(raw_events),
                "tx_fetch_failures": tx_fetch_failures,
                "truncated_by_budget": truncated_by_budget,
            },
        )
        return BackfillResult(
            gap=gap,
            raw_events=raw_events,
            decoded_transactions=decoded_txs,
            chain_events=chain_events,
            data_quality_events=dq_events,
            signatures_scanned=len(collected_sigs),
            transactions_fetched=len(raw_events),
            truncated_by_budget=truncated_by_budget,
        )
