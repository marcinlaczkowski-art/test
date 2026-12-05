"""System health monitoring for DB, Redis, Spool disk budget, and provider heartbeats."""

from __future__ import annotations

import inspect
import logging
import shutil
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from config.settings import BufferConfig, mask_sensitive_text
from infrastructure.connection_manager import ConnectionManager

if TYPE_CHECKING:
    from data.durable_event_buffer import DurableEventBuffer

logger = logging.getLogger(__name__)

HealthStatus = Literal["HEALTHY", "DEGRADED", "UNHEALTHY"]


class HealthMonitor:
    """Evaluates overall system health across DB, Redis, durable spool, and stream providers."""

    def __init__(
        self,
        *,
        buffer_config: BufferConfig | None = None,
        spool_buffer: DurableEventBuffer | None = None,
        connection_manager: ConnectionManager | None = None,
        db_check_fn: Callable[[], Awaitable[bool] | bool] | None = None,
        redis_check_fn: Callable[[], Awaitable[bool] | bool] | None = None,
        expected_providers: Sequence[str] = (),
        heartbeat_max_age_s: float = 30.0,
        spool_warn_ratio: float = 0.80,
    ) -> None:
        self._buffer_config = buffer_config or BufferConfig()
        self._spool_buffer = spool_buffer
        self._connection_manager = connection_manager
        self._db_check_fn = db_check_fn
        self._redis_check_fn = redis_check_fn
        self._expected_providers = tuple(expected_providers)
        self._heartbeat_max_age_s = heartbeat_max_age_s
        self._spool_warn_ratio = spool_warn_ratio

    async def _run_check(
        self,
        fn: Callable[[], Awaitable[bool] | bool] | None,
    ) -> tuple[bool | None, str | None]:
        if fn is None:
            return None, "not_configured"
        try:
            result = fn()
            ok = bool(await result if inspect.isawaitable(result) else result)
            return ok, None if ok else "check_returned_false"
        except Exception as exc:
            return False, mask_sensitive_text(f"{type(exc).__name__}: {exc}")[:300]

    def _check_spool(self) -> tuple[HealthStatus, dict[str, Any], list[str]]:
        if self._spool_buffer is not None:
            spool_dir = self._spool_buffer.spool_dir
            max_spool_mb = self._spool_buffer.max_spool_disk_mb
            min_free_mb = self._spool_buffer.min_free_disk_mb
            spool_bytes = self._spool_buffer.total_spool_bytes()
        else:
            spool_dir = self._buffer_config.spool_dir
            max_spool_mb = float(self._buffer_config.max_spool_disk_mb)
            min_free_mb = float(self._buffer_config.min_free_disk_mb)
            spool_bytes = (
                sum(p.stat().st_size for p in spool_dir.iterdir() if p.is_file())
                if spool_dir.exists()
                else 0
            )

        probe_path = spool_dir if spool_dir.exists() else Path.cwd()
        usage = shutil.disk_usage(probe_path)
        free_disk_mb = usage.free / (1024 * 1024)
        spool_mb = spool_bytes / (1024 * 1024)
        ratio = spool_mb / max_spool_mb if max_spool_mb > 0 else 1.0

        reasons: list[str] = []
        status: HealthStatus = "HEALTHY"
        if free_disk_mb < min_free_mb:
            status = "UNHEALTHY"
            reasons.append(
                f"spool_free_disk_low ({free_disk_mb:.1f}MB < {min_free_mb:.1f}MB)"
            )
        elif spool_mb >= max_spool_mb:
            status = "UNHEALTHY"
            reasons.append(f"spool_quota_exceeded ({spool_mb:.2f}MB >= {max_spool_mb:.2f}MB)")
        elif ratio >= self._spool_warn_ratio:
            status = "DEGRADED"
            reasons.append(f"spool_usage_high ({ratio * 100:.1f}%)")

        info = {
            "status": status,
            "spool_dir": str(spool_dir),
            "spool_mb": round(spool_mb, 4),
            "max_spool_disk_mb": max_spool_mb,
            "free_disk_mb": round(free_disk_mb, 2),
            "min_free_disk_mb": min_free_mb,
            "utilization_ratio": round(ratio, 4),
        }
        return status, info, reasons

    def _check_providers(self, now_utc: datetime) -> tuple[HealthStatus, dict[str, Any], list[str]]:
        if self._connection_manager is None:
            return "HEALTHY", {"configured": False, "providers": {}}, []

        statuses = self._connection_manager.all_statuses()
        targets = self._expected_providers or tuple(statuses.keys())
        provider_details: dict[str, Any] = {}
        unhealthy_providers: list[str] = []

        for prov in targets:
            st = statuses.get(prov)
            healthy = self._connection_manager.is_provider_healthy(
                prov,
                max_heartbeat_age_s=self._heartbeat_max_age_s,
                now=now_utc,
            )
            if not healthy:
                unhealthy_providers.append(prov)
            provider_details[prov] = {
                "healthy": healthy,
                "state": str(st.state) if st is not None else "UNKNOWN",
                "last_heartbeat_at": st.last_heartbeat_at.isoformat()
                if st is not None and st.last_heartbeat_at is not None
                else None,
                "reconnect_count": st.reconnect_count if st is not None else 0,
                "error_count": st.error_count if st is not None else 0,
            }

        reasons: list[str] = []
        status: HealthStatus = "HEALTHY"
        if targets and len(unhealthy_providers) == len(targets):
            status = "UNHEALTHY"
            reasons.append(f"all_providers_unhealthy ({', '.join(unhealthy_providers)})")
        elif unhealthy_providers:
            status = "DEGRADED"
            reasons.append(f"degraded_providers ({', '.join(unhealthy_providers)})")

        return status, {"configured": True, "providers": provider_details}, reasons

    async def check(self) -> dict[str, Any]:
        """Run all component health checks and return `HEALTHY | DEGRADED | UNHEALTHY` summary."""
        now_utc = datetime.now(UTC)
        reasons: list[str] = []

        db_ok, db_err = await self._run_check(self._db_check_fn)
        redis_ok, redis_err = await self._run_check(self._redis_check_fn)
        spool_status, spool_info, spool_reasons = self._check_spool()
        prov_status, prov_info, prov_reasons = self._check_providers(now_utc)

        reasons.extend(spool_reasons)
        reasons.extend(prov_reasons)

        overall: HealthStatus = "HEALTHY"
        if db_ok is False:
            overall = "UNHEALTHY"
            reasons.append(f"database_unreachable ({db_err})")
        if spool_status == "UNHEALTHY" or prov_status == "UNHEALTHY":
            overall = "UNHEALTHY"

        if overall != "UNHEALTHY":
            if redis_ok is False:
                overall = "DEGRADED"
                reasons.append(f"redis_unreachable ({redis_err})")
            if spool_status == "DEGRADED" or prov_status == "DEGRADED":
                overall = "DEGRADED"

        if redis_ok is False and overall == "UNHEALTHY":
            reasons.append(f"redis_unreachable ({redis_err})")

        return {
            "status": overall,
            "checked_at_utc": now_utc.isoformat(),
            "reasons": reasons,
            "components": {
                "database": {
                    "status": "HEALTHY"
                    if db_ok is True
                    else ("UNHEALTHY" if db_ok is False else "UNKNOWN"),
                    "ok": db_ok,
                    "error": db_err,
                },
                "redis": {
                    "status": "HEALTHY"
                    if redis_ok is True
                    else ("DEGRADED" if redis_ok is False else "UNKNOWN"),
                    "ok": redis_ok,
                    "error": redis_err,
                },
                "spool": spool_info,
                "providers": prov_info,
            },
        }
