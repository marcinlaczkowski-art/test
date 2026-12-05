"""Circuit breaker protecting downstream DB/RPC dependencies from cascading failure."""

from __future__ import annotations

import inspect
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, TypeVar

from config.settings import mask_sensitive_text
from data.models import DataQualityEventModel

if not DataQualityEventModel.__pydantic_complete__:
    DataQualityEventModel.model_rebuild(_types_namespace={"Literal": Literal})

logger = logging.getLogger(__name__)

T = TypeVar("T")


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreakerOpenError(RuntimeError):
    """Raised when a call is rejected because the circuit breaker is OPEN."""


class CircuitBreaker:
    """Three-state circuit breaker (`CLOSED`, `OPEN`, `HALF_OPEN`) with event callback."""

    def __init__(
        self,
        *,
        name: str = "default",
        failure_threshold: int = 5,
        recovery_timeout_s: float = 30.0,
        half_open_max_calls: int = 1,
        expected_exceptions: tuple[type[BaseException], ...] = (Exception,),
        on_state_change: Callable[[DataQualityEventModel], Any] | None = None,
        provider: str = "system",
        clock: Callable[[], float] = time.monotonic,
        max_recorded_events: int = 500,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if recovery_timeout_s <= 0.0:
            raise ValueError("recovery_timeout_s must be > 0")
        if half_open_max_calls < 1:
            raise ValueError("half_open_max_calls must be >= 1")

        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout_s = recovery_timeout_s
        self.half_open_max_calls = half_open_max_calls
        self.expected_exceptions = expected_exceptions
        self.on_state_change = on_state_change
        self.provider = provider
        self._clock = clock

        self._state: CircuitState = CircuitState.CLOSED
        self._failure_count: int = 0
        self._opened_at: float | None = None
        self._half_open_in_flight: int = 0
        self._events: deque[DataQualityEventModel] = deque(maxlen=max_recorded_events)

    @property
    def state(self) -> CircuitState:
        """Return current circuit state, advancing OPEN -> HALF_OPEN when timeout elapses."""
        self._maybe_transition_to_half_open_sync()
        return self._state

    @property
    def failure_count(self) -> int:
        return self._failure_count

    @property
    def state_events(self) -> list[DataQualityEventModel]:
        return list(self._events)

    def _build_state_event(
        self,
        old_state: CircuitState,
        new_state: CircuitState,
        *,
        reason: str,
    ) -> DataQualityEventModel:
        severity: Literal["INFO", "WARN", "ERROR", "CRITICAL"] = "INFO"
        if new_state == CircuitState.OPEN:
            severity = "ERROR"
        elif new_state == CircuitState.HALF_OPEN:
            severity = "WARN"
        return DataQualityEventModel(
            event_type="CIRCUIT_BREAKER_STATE_CHANGE",
            severity=severity,
            provider=self.provider,
            ts_recv=datetime.now(UTC),
            details={
                "breaker": self.name,
                "old_state": str(old_state),
                "new_state": str(new_state),
                "failure_count": self._failure_count,
                "reason": mask_sensitive_text(reason)[:500],
            },
        )

    def _emit_sync(self, event: DataQualityEventModel) -> None:
        self._events.append(event)
        if self.on_state_change is not None:
            res = self.on_state_change(event)
            if inspect.isawaitable(res):
                close_fn = getattr(res, "close", None)
                if callable(close_fn):
                    close_fn()
                raise RuntimeError("Async on_state_change callback requires async circuit breaker methods.")

    async def _emit_async(self, event: DataQualityEventModel) -> None:
        self._events.append(event)
        if self.on_state_change is not None:
            res = self.on_state_change(event)
            if inspect.isawaitable(res):
                await res

    def _transition_sync(self, new_state: CircuitState, *, reason: str) -> None:
        old_state = self._state
        if old_state == new_state:
            return
        self._state = new_state
        event = self._build_state_event(old_state, new_state, reason=reason)
        logger.warning(
            "CircuitBreaker '%s' transitioned %s -> %s (%s)",
            self.name,
            old_state,
            new_state,
            mask_sensitive_text(reason),
        )
        self._emit_sync(event)

    async def _transition_async(self, new_state: CircuitState, *, reason: str) -> None:
        old_state = self._state
        if old_state == new_state:
            return
        self._state = new_state
        event = self._build_state_event(old_state, new_state, reason=reason)
        logger.warning(
            "CircuitBreaker '%s' transitioned %s -> %s (%s)",
            self.name,
            old_state,
            new_state,
            mask_sensitive_text(reason),
        )
        await self._emit_async(event)

    def _should_half_open(self) -> bool:
        return (
            self._state == CircuitState.OPEN
            and self._opened_at is not None
            and (self._clock() - self._opened_at) >= self.recovery_timeout_s
        )

    def _maybe_transition_to_half_open_sync(self) -> None:
        if self._should_half_open():
            self._half_open_in_flight = 0
            self._transition_sync(CircuitState.HALF_OPEN, reason="recovery_timeout_elapsed")

    async def _maybe_transition_to_half_open_async(self) -> None:
        if self._should_half_open():
            self._half_open_in_flight = 0
            await self._transition_async(CircuitState.HALF_OPEN, reason="recovery_timeout_elapsed")

    def allow_request(self) -> bool:
        """Check and reserve permission for an upcoming call synchronously."""
        self._maybe_transition_to_half_open_sync()
        if self._state == CircuitState.OPEN:
            return False
        if self._state == CircuitState.HALF_OPEN:
            if self._half_open_in_flight >= self.half_open_max_calls:
                return False
            self._half_open_in_flight += 1
            return True
        return True

    async def _allow_request_async(self) -> bool:
        await self._maybe_transition_to_half_open_async()
        if self._state == CircuitState.OPEN:
            return False
        if self._state == CircuitState.HALF_OPEN:
            if self._half_open_in_flight >= self.half_open_max_calls:
                return False
            self._half_open_in_flight += 1
            return True
        return True

    def record_success(self) -> None:
        """Record a successful invocation and close the breaker if HALF_OPEN."""
        if self._state == CircuitState.HALF_OPEN:
            self._failure_count = 0
            self._opened_at = None
            self._half_open_in_flight = 0
            self._transition_sync(CircuitState.CLOSED, reason="half_open_probe_succeeded")
        elif self._state == CircuitState.CLOSED:
            self._failure_count = 0

    async def record_success_async(self) -> None:
        """Async variant of `record_success` supporting async callbacks."""
        if self._state == CircuitState.HALF_OPEN:
            self._failure_count = 0
            self._opened_at = None
            self._half_open_in_flight = 0
            await self._transition_async(CircuitState.CLOSED, reason="half_open_probe_succeeded")
        elif self._state == CircuitState.CLOSED:
            self._failure_count = 0

    def record_failure(self, exc: BaseException | None = None) -> None:
        """Record a failed invocation and open the breaker when threshold is reached."""
        reason = f"{type(exc).__name__}: {exc}" if exc is not None else "failure_recorded"
        self._failure_count += 1
        if self._state == CircuitState.HALF_OPEN:
            self._opened_at = self._clock()
            self._half_open_in_flight = 0
            self._transition_sync(CircuitState.OPEN, reason=f"half_open_probe_failed ({reason})")
        elif self._state == CircuitState.CLOSED and self._failure_count >= self.failure_threshold:
            self._opened_at = self._clock()
            self._transition_sync(CircuitState.OPEN, reason=f"threshold_reached ({reason})")

    async def record_failure_async(self, exc: BaseException | None = None) -> None:
        """Async variant of `record_failure` supporting async callbacks."""
        reason = f"{type(exc).__name__}: {exc}" if exc is not None else "failure_recorded"
        self._failure_count += 1
        if self._state == CircuitState.HALF_OPEN:
            self._opened_at = self._clock()
            self._half_open_in_flight = 0
            await self._transition_async(CircuitState.OPEN, reason=f"half_open_probe_failed ({reason})")
        elif self._state == CircuitState.CLOSED and self._failure_count >= self.failure_threshold:
            self._opened_at = self._clock()
            await self._transition_async(CircuitState.OPEN, reason=f"threshold_reached ({reason})")

    def reset(self) -> None:
        """Manually reset the circuit breaker back to CLOSED."""
        self._failure_count = 0
        self._opened_at = None
        self._half_open_in_flight = 0
        self._transition_sync(CircuitState.CLOSED, reason="manual_reset")

    async def call(
        self,
        fn: Callable[..., Awaitable[T] | T],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        """Execute an async or sync callable guarded by this circuit breaker."""
        if not await self._allow_request_async():
            raise CircuitBreakerOpenError(f"CircuitBreaker '{self.name}' is OPEN.")
        try:
            result = fn(*args, **kwargs)
            value = await result if inspect.isawaitable(result) else result
        except self.expected_exceptions as exc:
            await self.record_failure_async(exc)
            raise
        except BaseException:
            if self._state == CircuitState.HALF_OPEN and self._half_open_in_flight > 0:
                self._half_open_in_flight -= 1
            raise
        await self.record_success_async()
        return value
