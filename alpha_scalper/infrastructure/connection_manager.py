"""Provider stream state tracking and token-bucket rate limiters."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from config.settings import Settings, mask_sensitive_text
from data.models import ensure_utc

logger = logging.getLogger(__name__)


class StreamState(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    DEGRADED = "DEGRADED"
    RECONNECTING = "RECONNECTING"
    CLOSED = "CLOSED"


class AsyncRateLimiter:
    """Async token-bucket rate limiter protecting co-located services from 429s."""

    def __init__(
        self,
        max_rps: float,
        *,
        burst: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_rps <= 0.0:
            raise ValueError("max_rps must be > 0")
        if burst < 1.0:
            raise ValueError("burst must be >= 1.0")
        self.max_rps = float(max_rps)
        self.capacity = float(burst)
        self._clock = clock
        self._tokens = float(burst)
        self._last_refill = clock()
        self._lock = asyncio.Lock()

    def _refill(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill)
        self._tokens = min(self.capacity, self._tokens + elapsed * self.max_rps)
        self._last_refill = now

    def try_acquire(self, tokens: float = 1.0) -> bool:
        """Attempt non-blocking token acquisition."""
        if tokens <= 0.0:
            raise ValueError("tokens must be > 0")
        if tokens > self.capacity:
            raise ValueError("requested tokens exceed bucket capacity")
        self._refill(self._clock())
        if self._tokens >= tokens:
            self._tokens -= tokens
            return True
        return False

    async def acquire(self, tokens: float = 1.0, timeout_s: float | None = None) -> float:
        """Reserve `tokens` and sleep as needed to honor `max_rps`. Returns waited seconds."""
        if tokens <= 0.0:
            raise ValueError("tokens must be > 0")
        if tokens > self.capacity:
            raise ValueError("requested tokens exceed bucket capacity")

        async with self._lock:
            self._refill(self._clock())
            if self._tokens >= tokens:
                self._tokens -= tokens
                return 0.0
            deficit = tokens - self._tokens
            wait_s = deficit / self.max_rps
            if timeout_s is not None and wait_s > timeout_s:
                raise TimeoutError(
                    f"Rate limiter wait {wait_s:.3f}s exceeds timeout {timeout_s:.3f}s"
                )
            self._tokens -= tokens

        await asyncio.sleep(wait_s)
        return wait_s


class ProviderConnectionStatus(BaseModel):
    """Observed stream state and heartbeat metadata for one upstream provider."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    state: StreamState = StreamState.DISCONNECTED
    last_connected_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    last_disconnected_at: datetime | None = None
    reconnect_count: int = 0
    error_count: int = 0
    last_error: str | None = None
    rate_limiter_rps: float | None = None


class ConnectionManager:
    """Tracks provider stream states and enforces configured RPS budgets."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        helius_max_rps: float | None = None,
        pf_proxy_max_rps: float | None = None,
        rpc_backfill_max_rps: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        h_rps = (
            helius_max_rps
            if helius_max_rps is not None
            else (settings.HELIUS_CONFIG.max_rps_budget if settings is not None else 4.0)
        )
        pf_rps = (
            pf_proxy_max_rps
            if pf_proxy_max_rps is not None
            else (settings.SOLANA_RPC_CONFIG.pf_proxy_max_rps_budget if settings is not None else 0.5)
        )
        backfill_rps = (
            rpc_backfill_max_rps
            if rpc_backfill_max_rps is not None
            else (settings.SOLANA_RPC_CONFIG.backfill_max_rps_budget if settings is not None else 2.0)
        )

        self._limiters: dict[str, AsyncRateLimiter] = {}
        self._statuses: dict[str, ProviderConnectionStatus] = {}

        self.register_provider("helius", max_rps=h_rps)
        self.register_provider("helius_backfill", max_rps=min(h_rps, backfill_rps))
        self.register_provider("pfproxy", max_rps=pf_rps)

    def register_rate_limiter(
        self,
        provider: str,
        max_rps: float,
        *,
        burst: float = 1.0,
    ) -> AsyncRateLimiter:
        limiter = AsyncRateLimiter(max_rps=max_rps, burst=burst, clock=self._clock)
        self._limiters[provider] = limiter
        if provider in self._statuses:
            self._statuses[provider].rate_limiter_rps = max_rps
        return limiter

    def register_provider(
        self,
        provider: str,
        *,
        max_rps: float | None = None,
        burst: float = 1.0,
    ) -> ProviderConnectionStatus:
        if max_rps is not None:
            self._limiters[provider] = AsyncRateLimiter(max_rps=max_rps, burst=burst, clock=self._clock)
        if provider not in self._statuses:
            self._statuses[provider] = ProviderConnectionStatus(
                provider=provider,
                rate_limiter_rps=max_rps,
            )
        elif max_rps is not None:
            self._statuses[provider].rate_limiter_rps = max_rps
        return self._statuses[provider]

    def _ensure_provider(self, provider: str) -> ProviderConnectionStatus:
        if provider not in self._statuses:
            return self.register_provider(provider)
        return self._statuses[provider]

    def set_state(
        self,
        provider: str,
        state: StreamState,
        *,
        error: str | None = None,
        ts: datetime | None = None,
    ) -> ProviderConnectionStatus:
        now = ensure_utc(ts) if ts is not None else datetime.now(UTC)
        assert now is not None
        status = self._ensure_provider(provider)
        status.state = state
        if state == StreamState.CONNECTED:
            status.last_connected_at = now
            status.last_heartbeat_at = now
        elif state in (StreamState.DISCONNECTED, StreamState.CLOSED):
            status.last_disconnected_at = now
        elif state == StreamState.RECONNECTING:
            status.reconnect_count += 1
        if error is not None:
            status.error_count += 1
            status.last_error = mask_sensitive_text(error)[:500]
        return status

    def record_heartbeat(
        self,
        provider: str,
        ts: datetime | None = None,
    ) -> ProviderConnectionStatus:
        now = ensure_utc(ts) if ts is not None else datetime.now(UTC)
        assert now is not None
        status = self._ensure_provider(provider)
        status.last_heartbeat_at = now
        if status.state in (StreamState.DISCONNECTED, StreamState.CONNECTING, StreamState.RECONNECTING):
            status.state = StreamState.CONNECTED
            if status.last_connected_at is None:
                status.last_connected_at = now
        return status

    def record_reconnect(self, provider: str, ts: datetime | None = None) -> ProviderConnectionStatus:
        return self.set_state(provider, StreamState.RECONNECTING, ts=ts)

    def get_limiter(self, provider: str) -> AsyncRateLimiter | None:
        return self._limiters.get(provider)

    async def acquire_rate_limit(
        self,
        provider: str,
        tokens: float = 1.0,
        timeout_s: float | None = None,
    ) -> float:
        """Enforce the provider's RPS budget if a rate limiter is configured."""
        limiter = self._limiters.get(provider)
        if limiter is None:
            return 0.0
        return await limiter.acquire(tokens=tokens, timeout_s=timeout_s)

    def get_status(self, provider: str) -> ProviderConnectionStatus | None:
        status = self._statuses.get(provider)
        return status.model_copy() if status is not None else None

    def all_statuses(self) -> dict[str, ProviderConnectionStatus]:
        return {k: v.model_copy() for k, v in self._statuses.items()}

    def is_provider_healthy(
        self,
        provider: str,
        *,
        max_heartbeat_age_s: float = 30.0,
        now: datetime | None = None,
    ) -> bool:
        status = self._statuses.get(provider)
        if status is None or status.state != StreamState.CONNECTED:
            return False
        if status.last_heartbeat_at is None:
            return False
        ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)
        assert ref_now is not None
        age_s = (ref_now - status.last_heartbeat_at).total_seconds()
        return age_s <= max_heartbeat_age_s
