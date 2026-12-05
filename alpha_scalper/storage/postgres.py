"""PostgreSQL + TimescaleDB storage backend and deterministic InMemoryDatabase."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import asyncpg

from config.settings import DatabaseConfig, mask_sensitive_text

if TYPE_CHECKING:
    from data.models import (
        CanonicalEventKey,
        ChainEventModel,
        CollectorSessionModel,
        CoverageGapModel,
        DataQualityEventModel,
        MarketInstanceModel,
        MarketLifecycleEventModel,
        ProgramVersionModel,
        RawEventModel,
        ReserveSnapshotModel,
        SwapEventModel,
        TokenModel,
    )

logger = logging.getLogger(__name__)

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


@runtime_checkable
class StorageBackend(Protocol):
    """Unified async interface implemented by PostgresDatabase and InMemoryDatabase."""

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def healthcheck(self) -> bool: ...

    async def run_migrations(self, migrations_dir: Path | None = None) -> list[str]: ...

    async def execute(self, query: str, *args: Any) -> str: ...

    async def executemany(self, query: str, args: Sequence[Sequence[Any]]) -> None: ...

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]: ...

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None: ...

    async def fetchval(self, query: str, *args: Any) -> Any: ...

    def transaction(self) -> AbstractAsyncContextManager[Any]: ...

    def masked_dsn(self) -> str: ...


class PostgresDatabase:
    """Async PostgreSQL + TimescaleDB connection pool wrapper using asyncpg."""

    def __init__(self, config: DatabaseConfig | None = None) -> None:
        self._config = config or DatabaseConfig()
        self._pool: asyncpg.Pool | None = None

    @property
    def config(self) -> DatabaseConfig:
        return self._config

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise ConnectionError("PostgresDatabase is not connected; call connect() first.")
        return self._pool

    def masked_dsn(self) -> str:
        return self._config.masked_dsn()

    async def connect(self) -> None:
        if self._pool is not None:
            return
        try:
            self._pool = await asyncpg.create_pool(
                dsn=self._config.dsn(),
                min_size=self._config.min_pool_size,
                max_size=self._config.max_pool_size,
                command_timeout=self._config.command_timeout_s,
                server_settings={"timezone": "UTC"},
            )
            logger.info("Connected to PostgreSQL pool (%s)", self.masked_dsn())
        except Exception as exc:
            self._pool = None
            logger.error("Failed to connect to PostgreSQL (%s): %s", self.masked_dsn(), mask_sensitive_text(str(exc)))
            raise

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            logger.info("Closed PostgreSQL pool (%s)", self.masked_dsn())

    async def healthcheck(self) -> bool:
        if self._pool is None:
            return False
        try:
            async with self._pool.acquire() as conn:
                val = await conn.fetchval("SELECT 1")
            return val == 1
        except Exception as exc:
            logger.warning(
                "PostgreSQL healthcheck failed (%s): %s",
                self.masked_dsn(),
                mask_sensitive_text(str(exc)),
            )
            return False

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[asyncpg.Connection]:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                yield conn

    async def execute(self, query: str, *args: Any) -> str:
        async with self.pool.acquire() as conn:
            return str(await conn.execute(query, *args))

    async def executemany(self, query: str, args: Sequence[Sequence[Any]]) -> None:
        if not args:
            return
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(query, args)

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, *args)
            return [dict(r) for r in rows]

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(query, *args)
            return dict(row) if row is not None else None

    async def fetchval(self, query: str, *args: Any) -> Any:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(query, *args)

    async def run_migrations(self, migrations_dir: Path | None = None) -> list[str]:
        target_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR
        if not target_dir.exists():
            raise FileNotFoundError(f"Migrations directory does not exist: {target_dir}")

        sql_files = sorted(target_dir.glob("*.sql"))
        newly_applied: list[str] = []

        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            existing_rows = await conn.fetch("SELECT filename, checksum FROM schema_migrations")
            applied_map: dict[str, str] = {str(r["filename"]): str(r["checksum"]) for r in existing_rows}

            for sql_path in sql_files:
                sql_text = sql_path.read_text(encoding="utf-8")
                checksum = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()
                if sql_path.name in applied_map:
                    if applied_map[sql_path.name] != checksum:
                        logger.warning(
                            "Migration %s checksum changed since initial apply (recorded=%s, current=%s); skipping re-run.",
                            sql_path.name,
                            applied_map[sql_path.name][:12],
                            checksum[:12],
                        )
                    continue

                async with conn.transaction():
                    await conn.execute(sql_text)
                    await conn.execute(
                        """
                        INSERT INTO schema_migrations (filename, checksum, applied_at)
                        VALUES ($1, $2, NOW())
                        ON CONFLICT (filename) DO UPDATE
                        SET checksum = EXCLUDED.checksum, applied_at = NOW();
                        """,
                        sql_path.name,
                        checksum,
                    )
                newly_applied.append(sql_path.name)
                logger.info("Applied database migration %s", sql_path.name)

        return newly_applied


class InMemoryDatabase:
    """Deterministic in-memory async StorageBackend with simulated outage toggle."""

    def __init__(self) -> None:
        self._available: bool = True
        self._connected: bool = False
        self._lock = asyncio.Lock()
        self._dq_seq: int = 0

        self.event_keys: dict[str, CanonicalEventKey] = {}
        self.raw_events: dict[tuple[str, datetime], RawEventModel] = {}
        self.chain_events: dict[tuple[str, datetime], ChainEventModel] = {}
        self.tokens: dict[str, TokenModel] = {}
        self.market_instances: dict[str, MarketInstanceModel] = {}
        self.market_lifecycle_events: list[MarketLifecycleEventModel] = []
        self.program_versions: dict[tuple[str, str], ProgramVersionModel] = {}
        self.swap_events: dict[tuple[str, datetime], SwapEventModel] = {}
        self.swap_events_by_key: dict[str, tuple[str, datetime]] = {}
        self.reserve_snapshots: list[ReserveSnapshotModel] = []
        self.collector_sessions: dict[str, CollectorSessionModel] = {}
        self.coverage_gaps: dict[str, CoverageGapModel] = {}
        self.data_quality_events: list[tuple[int, DataQualityEventModel]] = []
        self.schema_migrations: dict[str, tuple[str, datetime]] = {}
        self.research_runs: dict[str, dict[str, Any]] = {}
        self.research_cohort_summary: list[dict[str, Any]] = []

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    def next_dq_id(self) -> int:
        self._dq_seq += 1
        return self._dq_seq

    def set_available(self, available: bool) -> None:
        """Toggle availability to simulate database outages in tests."""
        self._available = available

    def ensure_available(self) -> None:
        if not self._available:
            raise ConnectionError("Database unavailable")

    def masked_dsn(self) -> str:
        return "memory://alpha_reader_writer@127.0.0.1/alpha_scalper"

    async def connect(self) -> None:
        self.ensure_available()
        self._connected = True

    async def close(self) -> None:
        self._connected = False

    async def healthcheck(self) -> bool:
        return self._available

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[InMemoryDatabase]:
        self.ensure_available()
        yield self

    async def run_migrations(self, migrations_dir: Path | None = None) -> list[str]:
        self.ensure_available()
        target_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR
        if not target_dir.exists():
            raise FileNotFoundError(f"Migrations directory does not exist: {target_dir}")

        newly_applied: list[str] = []
        for sql_path in sorted(target_dir.glob("*.sql")):
            sql_text = sql_path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()
            if sql_path.name in self.schema_migrations:
                continue
            self.schema_migrations[sql_path.name] = (checksum, datetime.now(UTC))
            newly_applied.append(sql_path.name)
        return newly_applied

    async def execute(self, query: str, *args: Any) -> str:
        self.ensure_available()
        _ = args
        if query.strip().upper() == "SELECT 1":
            return "SELECT 1"
        raise NotImplementedError("Direct raw SQL execution is not supported by InMemoryDatabase; use repositories.")

    async def executemany(self, query: str, args: Sequence[Sequence[Any]]) -> None:
        self.ensure_available()
        _ = (query, args)
        raise NotImplementedError("Direct raw SQL executemany is not supported by InMemoryDatabase; use repositories.")

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.ensure_available()
        _ = args
        if query.strip().upper() == "SELECT 1":
            return [{"?column?": 1}]
        raise NotImplementedError("Direct raw SQL fetch is not supported by InMemoryDatabase; use repositories.")

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        self.ensure_available()
        _ = args
        if query.strip().upper() == "SELECT 1":
            return {"?column?": 1}
        raise NotImplementedError("Direct raw SQL fetchrow is not supported by InMemoryDatabase; use repositories.")

    async def fetchval(self, query: str, *args: Any) -> Any:
        self.ensure_available()
        _ = args
        if query.strip().upper() == "SELECT 1":
            return 1
        raise NotImplementedError("Direct raw SQL fetchval is not supported by InMemoryDatabase; use repositories.")
