"""Helius WebSocket `logsSubscribe` adapter over a single connection.

Implements:
- Single-connection `logsSubscribe` (`{"mentions": [program_id]}`) for `PUMP_PROGRAM_ID`
  and `PUMPSWAP_PROGRAM_ID`.
- Strict gating by `HELIUS_CONFIG.ws_program_subscribe_enabled`, `max_credits_per_hour_guard`
  and a persisted daily budget `max_credits_per_day_guard`.
- Credit estimate by received data volume (Helius Standard WebSocket: 2 credits per 0.1 MB),
  not per notification.
- Rolling tx/min estimator vs empirical baseline (~33,754 tx/min) and `"Log truncated"`
  detection.
- Zero-secret logging (never logs raw `SOLANA_WS` URL or API keys).
- Deterministic `MOCK` and injected transport support for offline tests.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import urllib.parse
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import websockets

from config.settings import CollectorConfig, HeliusConfig, mask_sensitive_text
from data.idl_registry import DECODER_VERSION
from data.models import (
    CommitmentLevel,
    DataQualityEventModel,
    DataQualityFlag,
    IngestMode,
    RawEventModel,
)
from data.program_registry import PUMP_PROGRAM_ID, PUMPSWAP_PROGRAM_ID

EXPECTED_PROGRAM_TX_PER_MIN = 33_754
BYTES_PER_CREDIT_UNIT = 100_000  # Helius bills Standard WebSocket per 0.1 MB of delivered data
LEDGER_FLUSH_INTERVAL_S = 10.0


class CreditBudgetExhaustedError(PermissionError):
    """Raised when the persisted daily Helius credit budget for this collector is used up."""


class WsTransport(Protocol):
    """Minimal async WebSocket transport interface for live or mock injection."""

    async def send(self, data: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


@dataclass(slots=True)
class WsAdapterMetrics:
    """Telemetry for Helius WebSocket stream health and credit guardrails."""

    received_messages: int = 0
    notifications: int = 0
    truncated_logs: int = 0
    reconnects: int = 0
    subscription_acks: int = 0
    credits_guard_tripped: bool = False
    daily_guard_tripped: bool = False
    tx_per_min_window: float = 0.0
    bytes_per_min_window: float = 0.0
    estimated_credits_per_hour: float = 0.0
    credits_used_today: float = 0.0
    credits_day: str = ""
    expected_tx_per_min: int = EXPECTED_PROGRAM_TX_PER_MIN
    last_slot: int | None = None
    dq_events: list[DataQualityEventModel] = field(default_factory=list)


class HeliusWebSocketAdapter:
    """Single-connection Helius `logsSubscribe` client with credit guardrails."""

    PROVIDER_NAME = "helius_ws"

    def __init__(
        self,
        helius_config: HeliusConfig | None = None,
        collector_config: CollectorConfig | None = None,
        *,
        programs: Sequence[str] = (PUMP_PROGRAM_ID, PUMPSWAP_PROGRAM_ID),
        commitment: CommitmentLevel = CommitmentLevel.CONFIRMED,
        mock_mode: bool = False,
        transport_factory: Callable[[str], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.helius_config = helius_config or HeliusConfig()
        self.collector_config = collector_config or CollectorConfig()
        self.programs = tuple(programs)
        self.commitment = commitment
        self.mock_mode = mock_mode
        self._transport_factory = transport_factory
        self._clock = clock or time.monotonic

        self._ws: WsTransport | None = None
        self._req_id = 0
        self._pending_subs: dict[int, str] = {}
        self._active_subs: dict[int, str] = {}
        self._tx_timestamps: deque[float] = deque()
        self._byte_window: deque[tuple[float, int]] = deque()
        self._byte_window_total = 0
        self._ledger_dirty_since: float | None = None
        self._ledger_loaded = False
        self._msg_counter = 0
        self._stopped = False
        self.metrics = WsAdapterMetrics()

    def masked_host(self) -> str:
        """Return safe hostname without ever exposing query API keys."""
        raw = self.helius_config.solana_ws.get_secret_value().strip()
        if not raw:
            return "<unset>"
        parsed = urllib.parse.urlsplit(raw)
        return parsed.hostname or mask_sensitive_text(raw)

    def _build_subscribe_requests(self) -> list[dict[str, Any]]:
        reqs: list[dict[str, Any]] = []
        for pid in self.programs:
            self._req_id += 1
            self._pending_subs[self._req_id] = pid
            reqs.append(
                {
                    "jsonrpc": "2.0",
                    "id": self._req_id,
                    "method": "logsSubscribe",
                    "params": [
                        {"mentions": [pid]},
                        {"commitment": self.commitment.value},
                    ],
                }
            )
        return reqs

    def _record_tx_rate(self, now_mono: float) -> None:
        self._tx_timestamps.append(now_mono)
        cutoff = now_mono - 60.0
        while self._tx_timestamps and self._tx_timestamps[0] < cutoff:
            self._tx_timestamps.popleft()
        self.metrics.tx_per_min_window = float(len(self._tx_timestamps))

    # --- credit accounting (by data volume) -------------------------------------------
    @property
    def _metered(self) -> bool:
        """Only real connections cost credits (deterministic MOCK does not)."""
        return not self.mock_mode

    def _credits_for_bytes(self, nbytes: int) -> float:
        return nbytes / BYTES_PER_CREDIT_UNIT * self.helius_config.ws_credits_per_100kb

    @staticmethod
    def _utc_day() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%d")

    def _load_ledger(self) -> None:
        self._ledger_loaded = True
        day = self._utc_day()
        self.metrics.credits_day, self.metrics.credits_used_today = day, 0.0
        path = self.helius_config.credit_ledger_path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and data.get("day") == day:
            try:
                self.metrics.credits_used_today = float(data.get("credits", 0.0))
            except (TypeError, ValueError):
                self.metrics.credits_used_today = 0.0

    def flush_ledger(self) -> None:
        """Persist today's credit usage (survives restarts of the collector container)."""
        if not self._metered or not self._ledger_loaded:
            return
        path = self.helius_config.credit_ledger_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(
                json.dumps({"day": self.metrics.credits_day, "credits": round(self.metrics.credits_used_today, 3)}),
                encoding="utf-8",
            )
            tmp.replace(path)
            self._ledger_dirty_since = None
        except OSError as exc:
            self.metrics.dq_events.append(
                DataQualityEventModel(
                    event_type="CREDIT_LEDGER_WRITE_FAILED",
                    severity="ERROR",
                    provider=self.PROVIDER_NAME,
                    ts_recv=datetime.now(UTC),
                    details={"error": mask_sensitive_text(f"{type(exc).__name__}: {exc}")},
                )
            )

    def daily_budget_exhausted(self) -> bool:
        if not self._ledger_loaded:
            self._load_ledger()
        if self.metrics.credits_day != self._utc_day():  # new UTC day -> fresh budget
            self.flush_ledger()
            self._load_ledger()
        limit = self.helius_config.max_credits_per_day_guard
        return limit > 0 and self.metrics.credits_used_today >= limit

    def _trip(self, event_type: str, details: dict[str, Any]) -> None:
        self.metrics.dq_events.append(
            DataQualityEventModel(
                event_type=event_type,
                severity="CRITICAL",
                provider=self.PROVIDER_NAME,
                slot=self.metrics.last_slot,
                ts_recv=datetime.now(UTC),
                details=details,
            )
        )

    def _record_bytes(self, now_mono: float, nbytes: int) -> None:
        """Rolling 60 s data volume -> credits/hour estimate; cumulative daily credits -> hard budget."""
        self._byte_window.append((now_mono, nbytes))
        self._byte_window_total += nbytes
        cutoff = now_mono - 60.0
        while self._byte_window and self._byte_window[0][0] < cutoff:
            self._byte_window_total -= self._byte_window.popleft()[1]
        self.metrics.bytes_per_min_window = float(self._byte_window_total)
        self.metrics.estimated_credits_per_hour = self._credits_for_bytes(self._byte_window_total) * 60.0
        if not self._metered:
            return
        if not self._ledger_loaded or self.metrics.credits_day != self._utc_day():
            self.daily_budget_exhausted()  # load / roll over to the new UTC day
        self.metrics.credits_used_today += self._credits_for_bytes(nbytes)
        if self._ledger_dirty_since is None:
            self._ledger_dirty_since = now_mono
        elif now_mono - self._ledger_dirty_since >= LEDGER_FLUSH_INTERVAL_S:
            self.flush_ledger()
        if self.metrics.estimated_credits_per_hour > self.helius_config.max_credits_per_hour_guard:
            if not self.metrics.credits_guard_tripped:
                self.metrics.credits_guard_tripped = True
                self._trip(
                    "CREDIT_GUARD_EXCEEDED",
                    {
                        "estimated_credits_per_hour": round(self.metrics.estimated_credits_per_hour, 1),
                        "max_credits_per_hour_guard": self.helius_config.max_credits_per_hour_guard,
                        "bytes_per_min": self.metrics.bytes_per_min_window,
                        "tx_per_min": self.metrics.tx_per_min_window,
                    },
                )
        limit = self.helius_config.max_credits_per_day_guard
        if limit > 0 and self.metrics.credits_used_today >= limit and not self.metrics.daily_guard_tripped:
            self.metrics.daily_guard_tripped = True
            self.metrics.credits_guard_tripped = True
            self.flush_ledger()
            self._trip(
                "CREDIT_DAILY_BUDGET_EXHAUSTED",
                {
                    "credits_used_today": round(self.metrics.credits_used_today, 1),
                    "max_credits_per_day_guard": limit,
                    "day_utc": self.metrics.credits_day,
                },
            )

    def coverage_ratio_vs_baseline(self) -> float:
        """Ratio of observed tx/min against the empirical ~33,754 tx/min baseline."""
        return self.metrics.tx_per_min_window / float(EXPECTED_PROGRAM_TX_PER_MIN)

    async def connect(self) -> list[dict[str, Any]]:
        """Open single WebSocket connection (unless MOCK) and send `logsSubscribe` requests."""
        self._stopped = False
        self._pending_subs.clear()
        self._active_subs.clear()

        if self.mock_mode:
            return self._build_subscribe_requests()

        if not self.helius_config.ws_program_subscribe_enabled:
            raise PermissionError(
                "HELIUS_WS_PROGRAM_SUBSCRIBE_ENABLED is False: program-wide logsSubscribe is disabled "
                "to prevent unintended credit burn (~33,754 tx/min)."
            )

        if self.daily_budget_exhausted():
            self.metrics.daily_guard_tripped = self.metrics.credits_guard_tripped = True
            raise CreditBudgetExhaustedError(
                "HELIUS_MAX_CREDITS_PER_DAY reached for today (UTC): "
                f"{self.metrics.credits_used_today:.0f} >= {self.helius_config.max_credits_per_day_guard}; "
                "not opening a metered WebSocket connection."
            )
        self.metrics.daily_guard_tripped = False
        self.metrics.credits_guard_tripped = False

        ws_url = self.helius_config.solana_ws.get_secret_value().strip()
        if not ws_url and self._transport_factory is None:
            raise ValueError("SOLANA_WS is empty; cannot open live Helius WebSocket connection.")

        if self._transport_factory is not None:
            conn = self._transport_factory(ws_url)
            self._ws = await conn if asyncio.iscoroutine(conn) else conn
        else:
            self._ws = await websockets.connect(
                ws_url,
                ping_interval=20.0,
                ping_timeout=20.0,
                max_size=4 * 1024 * 1024,
            )

        reqs = self._build_subscribe_requests()
        assert self._ws is not None
        for req in reqs:
            await self._ws.send(json.dumps(req))
        return reqs

    async def close(self) -> None:
        """Close the WebSocket connection."""
        self._stopped = True
        self.flush_ledger()
        if self._ws is not None:
            await self._ws.close()
            self._ws = None

    def handle_raw_message(
        self,
        raw_text: str | bytes,
        *,
        ts_recv: datetime | None = None,
        ingest_mode: IngestMode | None = None,
    ) -> RawEventModel | None:
        """Parse one JSON-RPC message (subscription ack or `logsNotification`) into `RawEventModel`."""
        text = raw_text.decode("utf-8", errors="replace") if isinstance(raw_text, bytes) else raw_text
        recv_dt = ts_recv or datetime.now(UTC)
        now_mono = self._clock()
        self.metrics.received_messages += 1
        # every delivered frame is billed (acks and notifications alike)
        self._record_bytes(now_mono, len(raw_text) if isinstance(raw_text, bytes) else len(text.encode("utf-8")))

        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            self.metrics.dq_events.append(
                DataQualityEventModel(
                    event_type="INVALID_WS_JSON",
                    severity="WARN",
                    provider=self.PROVIDER_NAME,
                    ts_recv=recv_dt,
                    details={"error": str(exc)},
                )
            )
            return None

        if not isinstance(data, dict):
            return None

        # JSON-RPC subscription ack
        if "id" in data and "params" not in data:
            req_id = data.get("id")
            if isinstance(req_id, int) and req_id in self._pending_subs and "result" in data:
                pid = self._pending_subs.pop(req_id)
                sub_id = data["result"]
                if isinstance(sub_id, int):
                    self._active_subs[sub_id] = pid
                    self.metrics.subscription_acks += 1
            elif "error" in data:
                self.metrics.dq_events.append(
                    DataQualityEventModel(
                        event_type="WS_SUBSCRIPTION_ERROR",
                        severity="ERROR",
                        provider=self.PROVIDER_NAME,
                        ts_recv=recv_dt,
                        details={"error": mask_sensitive_text(str(data["error"]))},
                    )
                )
            return None

        params = data.get("params")
        if not isinstance(params, dict):
            return None

        result = params.get("result") or {}
        ctx = result.get("context") or {}
        val = result.get("value") or {}
        slot_val = ctx.get("slot")
        slot = int(slot_val) if slot_val is not None else None
        sig = val.get("signature")
        logs = val.get("logs") or []

        self.metrics.notifications += 1
        if slot is not None:
            self.metrics.last_slot = slot
        self._record_tx_rate(now_mono)

        if any("Log truncated" in str(line) for line in logs):
            self.metrics.truncated_logs += 1
            self.metrics.dq_events.append(
                DataQualityEventModel(
                    event_type=DataQualityFlag.LOG_TRUNCATED.value,
                    severity="WARN",
                    provider=self.PROVIDER_NAME,
                    slot=slot,
                    ts_recv=recv_dt,
                    details={"signature": sig},
                )
            )

        self._msg_counter += 1
        mode = ingest_mode or (IngestMode.MOCK if self.mock_mode else IngestMode.LIVE)
        payload_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        sub_id = params.get("subscription")

        return RawEventModel(
            id=f"ws-{self._msg_counter}-{payload_hash[:12]}",
            provider=self.PROVIDER_NAME,
            provider_message_id=f"{sub_id}:{sig or self._msg_counter}",
            event_type="logsNotification",
            payload=data,
            payload_hash=payload_hash,
            ts_recv=recv_dt,
            ts_published=None,
            slot=slot,
            signature=str(sig) if sig else None,
            commitment=self.commitment,
            ingest_mode=mode,
            collector_instance_id=self.collector_config.instance_id,
            decoder_version=DECODER_VERSION,
            created_at=recv_dt,
        )

    async def stream_events(
        self,
        *,
        max_events: int | None = None,
        stop_on_credit_guard: bool = True,
    ) -> AsyncIterator[RawEventModel]:
        """Yield `RawEventModel`s from the WebSocket connection (or synthetic mock messages)."""
        if self.mock_mode and self._transport_factory is None:
            # Delegate deterministic mock stream through handle_raw_message for end-to-end parsing
            from data.helius_laserstream_adapter import HeliusLaserStreamAdapter

            ls_mock = HeliusLaserStreamAdapter(
                mock_mode=True, collector_instance_id=self.collector_config.instance_id
            )
            count = 0
            async for raw in ls_mock.stream_events(max_events=max_events):
                wrapped = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "logsNotification",
                        "synthetic": True,
                        "mock_mint": raw.payload.get("mock_mint"),
                        "mock_pool": raw.payload.get("mock_pool"),
                        "params": {
                            "subscription": 1,
                            "result": {
                                "context": {"slot": raw.slot},
                                "value": {
                                    "signature": raw.signature,
                                    "logs": raw.payload["logs"],
                                    "err": raw.payload.get("err"),
                                    "blockTime": raw.payload.get("blockTime"),
                                },
                            },
                        },
                    }
                )
                parsed = self.handle_raw_message(
                    wrapped,
                    ts_recv=raw.ts_recv,
                    ingest_mode=IngestMode.MOCK,
                )
                if parsed is not None:
                    yield parsed
                    count += 1
                    if max_events is not None and count >= max_events:
                        return
            return

        if self._ws is None:
            await self.connect()

        emitted = 0
        while not self._stopped:
            if stop_on_credit_guard and self.metrics.credits_guard_tripped:
                await self.close()
                return
            assert self._ws is not None
            try:
                msg = await self._ws.recv()
            except StopAsyncIteration:
                return
            except Exception as exc:
                self.metrics.reconnects += 1
                self.metrics.dq_events.append(
                    DataQualityEventModel(
                        event_type="WS_RECONNECT",
                        severity="WARN",
                        provider=self.PROVIDER_NAME,
                        slot=self.metrics.last_slot,
                        ts_recv=datetime.now(UTC),
                        details={"error": mask_sensitive_text(f"{type(exc).__name__}: {exc}")},
                    )
                )
                if self._transport_factory is not None:
                    return
                await asyncio.sleep(self.collector_config.reconnect_delay_s)
                await self.connect()
                continue

            parsed = self.handle_raw_message(msg)
            if parsed is not None:
                yield parsed
                emitted += 1
                if max_events is not None and emitted >= max_events:
                    return
