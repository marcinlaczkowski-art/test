"""PumpPortal WebSocket adapter (`wss://pumpportal.fun/api/data`).

Free tier supports `subscribeNewToken` and `subscribeMigration` (matching
`PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py:pp_loop`). Per-token trade
subscriptions (`subscribeTokenTrade`) require an API key and are explicitly
marked `VerificationStatus.NOT_VERIFIED` when `PUMPPORTAL_API_KEY` is empty.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import websockets

from config.settings import CollectorConfig, PumpPortalConfig, mask_sensitive_text
from data.idl_registry import DECODER_VERSION
from data.models import (
    CommitmentLevel,
    DataQualityEventModel,
    IngestMode,
    RawEventModel,
    VerificationStatus,
)
from data.program_registry import b58encode


class PumpPortalTransport(Protocol):
    """Minimal async WebSocket transport interface for live or mock testing."""

    async def send(self, data: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PumpPortalSignal:
    """Normalized signal extracted from a PumpPortal WebSocket frame."""

    signal_type: Literal["new_token", "migration", "token_trade", "unknown"]
    mint: str | None
    signature: str | None
    pool_address: str | None
    trader: str | None
    creator: str | None
    name: str | None
    symbol: str | None
    uri: str | None
    ts_recv: datetime
    raw_event: RawEventModel


@dataclass(slots=True)
class PumpPortalMetrics:
    """Operational telemetry for PumpPortal WebSocket adapter."""

    messages_received: int = 0
    new_tokens: int = 0
    migrations: int = 0
    token_trades: int = 0
    reconnects: int = 0
    watched_tokens_count: int = 0
    dq_events: list[DataQualityEventModel] = field(default_factory=list)


class PumpPortalAdapter:
    """Single-connection PumpPortal WebSocket client with dynamic token subscriptions."""

    PROVIDER_NAME = "pumpportal"

    def __init__(
        self,
        config: PumpPortalConfig | None = None,
        collector_config: CollectorConfig | None = None,
        *,
        mock_mode: bool = False,
        transport_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.config = config or PumpPortalConfig()
        self.collector_config = collector_config or CollectorConfig()
        self.mock_mode = mock_mode
        self._transport_factory = transport_factory

        self._ws: PumpPortalTransport | None = None
        self._watched_tokens: list[str] = []
        self._msg_counter = 0
        self._stopped = False
        self.metrics = PumpPortalMetrics()

    def token_trade_stream_status(self) -> VerificationStatus:
        """Per-token trade stream is `NOT_VERIFIED` when `PUMPPORTAL_API_KEY` is empty."""
        if self.config.api_key_len == 0:
            return VerificationStatus.NOT_VERIFIED
        return VerificationStatus.VERIFIED_EMPIRICAL

    def effective_ws_url(self) -> str:
        """Build WS URL including API key query param if present (never log this return value)."""
        base = self.config.ws_url.strip()
        key = self.config.api_key.get_secret_value().strip()
        if not key:
            return base
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}api-key={key}"

    def _initial_subscription_messages(self) -> list[dict[str, Any]]:
        msgs: list[dict[str, Any]] = []
        if self.config.subscribe_new_token:
            msgs.append({"method": "subscribeNewToken"})
        if self.config.subscribe_migration:
            msgs.append({"method": "subscribeMigration"})
        if self._watched_tokens:
            msgs.append({"method": "subscribeTokenTrade", "keys": list(self._watched_tokens)})
        return msgs

    async def connect(self) -> list[dict[str, Any]]:
        """Open single WebSocket connection and send initial subscriptions."""
        self._stopped = False
        init_msgs = self._initial_subscription_messages()
        if self.mock_mode and self._transport_factory is None:
            return init_msgs

        url = self.effective_ws_url()
        if self._transport_factory is not None:
            conn = self._transport_factory(url)
            self._ws = await conn if asyncio.iscoroutine(conn) else conn
        else:
            self._ws = await websockets.connect(
                url,
                ping_interval=self.config.ping_interval_s,
                ping_timeout=self.config.ping_interval_s,
                max_size=2 * 1024 * 1024,
            )

        assert self._ws is not None
        for msg in init_msgs:
            await self._ws.send(json.dumps(msg))
        return init_msgs

    async def close(self) -> None:
        """Close the PumpPortal WebSocket connection."""
        self._stopped = True
        if self._ws is not None:
            await self._ws.close()
            self._ws = None

    async def subscribe_token_trades(self, mints: Sequence[str]) -> list[str]:
        """Dynamically subscribe to token trades (respecting `max_watched_token_trades`)."""
        if self.token_trade_stream_status() == VerificationStatus.NOT_VERIFIED:
            self.metrics.dq_events.append(
                DataQualityEventModel(
                    event_type="PUMPPORTAL_TOKEN_TRADES_NOT_VERIFIED",
                    severity="WARN",
                    provider=self.PROVIDER_NAME,
                    ts_recv=datetime.now(UTC),
                    details={
                        "reason": "PUMPPORTAL_API_KEY is empty; per-token trade stream is NOT_VERIFIED",
                        "requested_mints": len(mints),
                    },
                )
            )
        added: list[str] = []
        for m in mints:
            if m in self._watched_tokens:
                continue
            if len(self._watched_tokens) >= self.config.max_watched_token_trades:
                break
            self._watched_tokens.append(m)
            added.append(m)
        self.metrics.watched_tokens_count = len(self._watched_tokens)
        if added and self._ws is not None:
            await self._ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": added}))
        return added

    async def unsubscribe_token_trades(self, mints: Sequence[str]) -> list[str]:
        """Dynamically unsubscribe from token trades."""
        removed = [m for m in mints if m in self._watched_tokens]
        if removed:
            self._watched_tokens = [m for m in self._watched_tokens if m not in removed]
            self.metrics.watched_tokens_count = len(self._watched_tokens)
            if self._ws is not None:
                await self._ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": removed}))
        return removed

    def handle_raw_message(
        self,
        raw_text: str | bytes,
        *,
        ts_recv: datetime | None = None,
        ingest_mode: IngestMode | None = None,
    ) -> PumpPortalSignal | None:
        """Parse one PumpPortal JSON message into a `PumpPortalSignal` & `RawEventModel`."""
        text = raw_text.decode("utf-8", errors="replace") if isinstance(raw_text, bytes) else raw_text
        recv_dt = ts_recv or datetime.now(UTC)
        self.metrics.messages_received += 1

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None

        tx_type = str(data.get("txType") or "").lower()
        mint = data.get("mint")
        sig = data.get("signature")
        pool_addr = data.get("pool")

        if tx_type == "create":
            signal_type: Literal["new_token", "migration", "token_trade", "unknown"] = "new_token"
            self.metrics.new_tokens += 1
        elif tx_type == "migrate" or (mint and pool_addr and tx_type in ("", "migrate")):
            signal_type = "migration"
            self.metrics.migrations += 1
        elif tx_type in ("buy", "sell"):
            signal_type = "token_trade"
            self.metrics.token_trades += 1
        else:
            signal_type = "unknown"

        self._msg_counter += 1
        mode = ingest_mode or (IngestMode.MOCK if self.mock_mode else IngestMode.LIVE)
        payload_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()

        raw_event = RawEventModel(
            id=f"pp-{self._msg_counter}-{payload_hash[:12]}",
            provider=self.PROVIDER_NAME,
            provider_message_id=str(sig) if sig else f"pp-{self._msg_counter}",
            event_type=f"pumpportal_{signal_type}",
            payload=data,
            payload_hash=payload_hash,
            ts_recv=recv_dt,
            ts_published=None,
            slot=int(data["slot"]) if data.get("slot") is not None else None,
            signature=str(sig) if sig else None,
            commitment=CommitmentLevel.CONFIRMED,
            ingest_mode=mode,
            collector_instance_id=self.collector_config.instance_id,
            decoder_version=DECODER_VERSION,
            created_at=recv_dt,
        )

        return PumpPortalSignal(
            signal_type=signal_type,
            mint=str(mint) if mint else None,
            signature=str(sig) if sig else None,
            pool_address=str(pool_addr) if pool_addr else None,
            trader=str(data["traderPublicKey"]) if data.get("traderPublicKey") else None,
            creator=str(data["traderPublicKey"])
            if signal_type == "new_token" and data.get("traderPublicKey")
            else None,
            name=str(data["name"]) if data.get("name") else None,
            symbol=str(data["symbol"]) if data.get("symbol") else None,
            uri=str(data["uri"]) if data.get("uri") else None,
            ts_recv=recv_dt,
            raw_event=raw_event,
        )

    async def stream_signals(
        self,
        *,
        max_events: int | None = None,
    ) -> AsyncIterator[PumpPortalSignal]:
        """Yield `PumpPortalSignal` items from live WS, injected transport, or deterministic MOCK."""
        if self.mock_mode and self._transport_factory is None:
            base_dt = datetime(2026, 12, 5, 0, 0, 0, tzinfo=UTC)
            mint = b58encode(hashlib.sha256(b"pp-mock-mint").digest())
            pool = b58encode(hashlib.sha256(b"pp-mock-pool").digest())
            creator = b58encode(hashlib.sha256(b"pp-mock-creator").digest())
            samples = [
                {
                    "txType": "create",
                    "mint": mint,
                    "signature": "MockPPCreateSig11111111111111111111111111111111111111111",
                    "traderPublicKey": creator,
                    "name": "MockToken",
                    "symbol": "MOCK",
                    "uri": "https://example.invalid/mock.json",
                },
                {
                    "txType": "migrate",
                    "mint": mint,
                    "pool": pool,
                    "signature": "MockPPMigrateSig1111111111111111111111111111111111111111",
                },
            ]
            total = len(samples) if max_events is None else min(len(samples), max_events)
            for idx in range(total):
                sig = self.handle_raw_message(
                    json.dumps(samples[idx]),
                    ts_recv=base_dt + timedelta(seconds=idx * 5),
                    ingest_mode=IngestMode.MOCK,
                )
                if sig is not None:
                    yield sig
            return

        if self._ws is None:
            await self.connect()

        emitted = 0
        backoff = self.collector_config.reconnect_delay_s
        while not self._stopped:
            assert self._ws is not None
            try:
                msg = await self._ws.recv()
            except StopAsyncIteration:
                return
            except Exception as exc:
                self.metrics.reconnects += 1
                self.metrics.dq_events.append(
                    DataQualityEventModel(
                        event_type="PUMPPORTAL_RECONNECT",
                        severity="WARN",
                        provider=self.PROVIDER_NAME,
                        ts_recv=datetime.now(UTC),
                        details={"error": mask_sensitive_text(f"{type(exc).__name__}: {exc}")},
                    )
                )
                if self._transport_factory is not None:
                    return
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, self.collector_config.reconnect_max_delay_s)
                await self.connect()
                continue

            backoff = self.collector_config.reconnect_delay_s
            parsed = self.handle_raw_message(msg)
            if parsed is not None:
                yield parsed
                emitted += 1
                if max_events is not None and emitted >= max_events:
                    return
