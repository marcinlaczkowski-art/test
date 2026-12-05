"""Exponential backoff retry manager with full jitter and structured event logging."""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar

from config.settings import mask_sensitive_text
from data.models import DataQualityEventModel

if not DataQualityEventModel.__pydantic_complete__:
    DataQualityEventModel.model_rebuild(_types_namespace={"Literal": Literal})

logger = logging.getLogger(__name__)

T = TypeVar("T")


class RetryManager:
    """Executes async or sync operations with exponential backoff + full jitter."""

    def __init__(
        self,
        *,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        max_retries: int = 5,
        retryable_exceptions: tuple[type[BaseException], ...] = (Exception,),
        on_retry: Callable[[DataQualityEventModel], Any] | None = None,
        provider: str = "system",
        rng: random.Random | None = None,
        max_recorded_events: int = 1000,
    ) -> None:
        if base_delay < 0.0:
            raise ValueError("base_delay must be >= 0")
        if max_delay < base_delay:
            raise ValueError("max_delay must be >= base_delay")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")

        self.base_delay = base_delay
        self.max_delay = max_delay
        self.max_retries = max_retries
        self.retryable_exceptions = retryable_exceptions
        self.on_retry = on_retry
        self.provider = provider
        self._rng = rng or random.Random()
        self._events: deque[DataQualityEventModel] = deque(maxlen=max_recorded_events)

    def compute_delay(self, attempt: int) -> float:
        """Compute full-jitter delay in seconds for zero-indexed retry attempt."""
        if attempt < 0:
            raise ValueError("attempt must be >= 0")
        cap = min(self.max_delay, self.base_delay * (2**attempt))
        if cap <= 0.0:
            return 0.0
        return self._rng.uniform(0.0, cap)

    @property
    def retry_events(self) -> list[DataQualityEventModel]:
        """Return a snapshot of recorded retry/exhaustion system events."""
        return list(self._events)

    def clear_events(self) -> None:
        """Clear in-memory retry event buffer."""
        self._events.clear()

    def _build_event(
        self,
        *,
        event_type: str,
        severity: str,
        provider: str,
        operation: str,
        attempt: int,
        delay_s: float,
        exc: BaseException,
    ) -> DataQualityEventModel:
        safe_msg = mask_sensitive_text(str(exc))
        sev = severity if severity in ("INFO", "WARN", "ERROR", "CRITICAL") else "WARN"
        return DataQualityEventModel(
            event_type=event_type,
            severity=sev,  # type: ignore[arg-type]
            provider=provider,
            ts_recv=datetime.now(UTC),
            details={
                "operation": operation,
                "attempt": attempt,
                "max_retries": self.max_retries,
                "delay_s": round(delay_s, 6),
                "error_type": type(exc).__name__,
                "error_message": safe_msg[:500],
            },
        )

    async def _emit_async(self, event: DataQualityEventModel) -> None:
        self._events.append(event)
        if self.on_retry is not None:
            result = self.on_retry(event)
            if inspect.isawaitable(result):
                await result

    def _emit_sync(self, event: DataQualityEventModel) -> None:
        self._events.append(event)
        if self.on_retry is not None:
            result = self.on_retry(event)
            if inspect.isawaitable(result):
                close_fn = getattr(result, "close", None)
                if callable(close_fn):
                    close_fn()
                raise RuntimeError("Async on_retry callback cannot be awaited inside execute_sync().")

    async def execute(
        self,
        fn: Callable[..., Awaitable[T] | T],
        *args: Any,
        operation: str = "operation",
        provider: str | None = None,
        retryable_exceptions: tuple[type[BaseException], ...] | None = None,
        non_retryable_exceptions: tuple[type[BaseException], ...] = (),
        **kwargs: Any,
    ) -> T:
        """Run `fn(*args, **kwargs)` asynchronously with full-jitter retries."""
        retry_on = retryable_exceptions if retryable_exceptions is not None else self.retryable_exceptions
        prov = provider or self.provider

        for attempt in range(self.max_retries + 1):
            try:
                result = fn(*args, **kwargs)
                if inspect.isawaitable(result):
                    return await result
                return result
            except BaseException as exc:
                if isinstance(exc, non_retryable_exceptions) or not isinstance(exc, retry_on):
                    raise
                if attempt >= self.max_retries:
                    exhausted = self._build_event(
                        event_type="RETRY_EXHAUSTED",
                        severity="ERROR",
                        provider=prov,
                        operation=operation,
                        attempt=attempt + 1,
                        delay_s=0.0,
                        exc=exc,
                    )
                    await self._emit_async(exhausted)
                    logger.error(
                        "Retries exhausted for %s (provider=%s, attempts=%d, error=%s)",
                        operation,
                        prov,
                        attempt + 1,
                        mask_sensitive_text(str(exc)),
                    )
                    raise

                delay = self.compute_delay(attempt)
                event = self._build_event(
                    event_type="RETRY_ATTEMPT",
                    severity="WARN",
                    provider=prov,
                    operation=operation,
                    attempt=attempt + 1,
                    delay_s=delay,
                    exc=exc,
                )
                await self._emit_async(event)
                logger.warning(
                    "Retry %d/%d for %s (provider=%s) in %.3fs after %s: %s",
                    attempt + 1,
                    self.max_retries,
                    operation,
                    prov,
                    delay,
                    type(exc).__name__,
                    mask_sensitive_text(str(exc)),
                )
                if delay > 0.0:
                    await asyncio.sleep(delay)

        raise RuntimeError("Unreachable retry loop termination")

    def execute_sync(
        self,
        fn: Callable[..., T],
        *args: Any,
        operation: str = "operation",
        provider: str | None = None,
        retryable_exceptions: tuple[type[BaseException], ...] | None = None,
        non_retryable_exceptions: tuple[type[BaseException], ...] = (),
        **kwargs: Any,
    ) -> T:
        """Run synchronous `fn(*args, **kwargs)` with full-jitter retries."""
        retry_on = retryable_exceptions if retryable_exceptions is not None else self.retryable_exceptions
        prov = provider or self.provider

        for attempt in range(self.max_retries + 1):
            try:
                return fn(*args, **kwargs)
            except BaseException as exc:
                if isinstance(exc, non_retryable_exceptions) or not isinstance(exc, retry_on):
                    raise
                if attempt >= self.max_retries:
                    exhausted = self._build_event(
                        event_type="RETRY_EXHAUSTED",
                        severity="ERROR",
                        provider=prov,
                        operation=operation,
                        attempt=attempt + 1,
                        delay_s=0.0,
                        exc=exc,
                    )
                    self._emit_sync(exhausted)
                    logger.error(
                        "Retries exhausted for %s (provider=%s, attempts=%d, error=%s)",
                        operation,
                        prov,
                        attempt + 1,
                        mask_sensitive_text(str(exc)),
                    )
                    raise

                delay = self.compute_delay(attempt)
                event = self._build_event(
                    event_type="RETRY_ATTEMPT",
                    severity="WARN",
                    provider=prov,
                    operation=operation,
                    attempt=attempt + 1,
                    delay_s=delay,
                    exc=exc,
                )
                self._emit_sync(event)
                logger.warning(
                    "Retry %d/%d for %s (provider=%s) in %.3fs after %s: %s",
                    attempt + 1,
                    self.max_retries,
                    operation,
                    prov,
                    delay,
                    type(exc).__name__,
                    mask_sensitive_text(str(exc)),
                )
                if delay > 0.0:
                    time.sleep(delay)

        raise RuntimeError("Unreachable retry loop termination")
