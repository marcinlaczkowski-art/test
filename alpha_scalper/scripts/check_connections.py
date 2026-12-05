"""Stage 0 configuration locks, spool writability, and DB/Redis connectivity check."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

from config.settings import get_settings, mask_sensitive_text


def _check_dir_writable(path: Path) -> dict[str, Any]:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".stage0_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        usage = shutil.disk_usage(path)
        return {
            "path": str(path),
            "writable": True,
            "free_mb": round(usage.free / (1024 * 1024), 1),
        }
    except OSError as exc:
        return {"path": str(path), "writable": False, "error": str(exc)}


async def _check_postgres(dsn: str, timeout_s: float) -> dict[str, Any]:
    import asyncpg

    try:
        conn = await asyncpg.connect(dsn=dsn, timeout=timeout_s)
        try:
            val = await conn.fetchval("SELECT 1")
            return {"ok": val == 1, "status": "CONNECTED"}
        finally:
            await conn.close()
    except Exception as exc:
        return {"ok": False, "status": "ERROR", "error": mask_sensitive_text(str(exc))}


async def _check_redis(url: str, timeout_s: float) -> dict[str, Any]:
    import redis.asyncio as aioredis

    client = aioredis.from_url(url, socket_connect_timeout=timeout_s, socket_timeout=timeout_s)
    try:
        pong = await client.ping()
        return {"ok": bool(pong), "status": "CONNECTED" if pong else "FAILED"}
    except Exception as exc:
        return {"ok": False, "status": "ERROR", "error": mask_sensitive_text(str(exc))}
    finally:
        await client.aclose()


def run_check_connections(*, healthcheck_only: bool = False, mock: bool = False) -> int:
    """Verify Stage 0 safety locks, masked endpoints, disk spool, and DB/Redis health."""
    settings = get_settings()

    locks = {
        "trading_disabled": settings.TRADING_ENABLED is False,
        "signing_disabled": settings.SIGNING_ENABLED is False,
        "direct_pumpfun_api_forbidden": settings.SOLANA_RPC_CONFIG.allow_direct_pumpfun_frontend_api is False,
        "observe_from_creation": settings.LIFECYCLE_CONFIG.observe_from_creation is True,
        "synthetic_availability_forbidden": settings.TIMESTAMP_CONFIG.allow_synthetic_availability_ts is False,
        "secret_masking_enforced": settings.LOGGING_CONFIG.mask_secrets is True,
    }
    locks_ok = all(locks.values())

    dirs = {
        "spool_dir": _check_dir_writable(settings.BUFFER_CONFIG.spool_dir),
        "research_dir": _check_dir_writable(settings.RESEARCH_CONFIG.output_dir),
        "export_dir": _check_dir_writable(settings.RESEARCH_CONFIG.export_dir),
        "log_dir": _check_dir_writable(settings.LOGGING_CONFIG.log_dir),
    }
    dirs_ok = all(bool(d["writable"]) for d in dirs.values())

    if mock:
        pg_status: dict[str, Any] = {"ok": True, "status": "MOCK_SKIPPED"}
        redis_status: dict[str, Any] = {"ok": True, "status": "MOCK_SKIPPED"}
    else:
        pg_status = asyncio.run(
            _check_postgres(settings.DATABASE_CONFIG.dsn(), min(5.0, settings.DATABASE_CONFIG.command_timeout_s))
        )
        redis_status = asyncio.run(
            _check_redis(settings.REDIS_CONFIG.url(), min(5.0, settings.REDIS_CONFIG.socket_timeout_s))
        )

    overall_ok = locks_ok and dirs_ok and (
        True if (mock or healthcheck_only and locks_ok and dirs_ok and pg_status["ok"] and redis_status["ok"])
        else (pg_status["ok"] and redis_status["ok"])
    )
    if healthcheck_only and mock:
        overall_ok = locks_ok and dirs_ok

    report = {
        "status": "OK" if overall_ok else "DEGRADED",
        "mode": "MOCK" if mock else "LIVE_PROBE",
        "healthcheck_only": healthcheck_only,
        "stage0_locks": locks,
        "settings_summary": settings.safe_summary(),
        "directories": dirs,
        "postgres": pg_status,
        "redis": redis_status,
    }
    print(json.dumps(report, indent=2))
    return 0 if overall_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify Stage 0 locks, spool, and DB/Redis connectivity.")
    parser.add_argument("--healthcheck-only", action="store_true", help="Run non-mutating health check.")
    parser.add_argument("--mock", action="store_true", help="Skip external Postgres/Redis network calls.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_check_connections(healthcheck_only=args.healthcheck_only, mock=args.mock)


if __name__ == "__main__":
    raise SystemExit(main())
