"""Redis cache wrapper and InMemoryRedisCache fallback with strict secret masking."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Protocol, runtime_checkable

import redis.asyncio as aioredis

from config.settings import RedisConfig, mask_sensitive_text

logger = logging.getLogger(__name__)


@runtime_checkable
class RedisBackend(Protocol):
    """Unified async interface implemented by RedisCache and InMemoryRedisCache."""

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def healthcheck(self) -> bool: ...

    def masked_url(self) -> str: ...

    async def get_json(self, key: str) -> Any | None: ...

    async def set_json(self, key: str, value: Any, ttl_seconds: int | None = None) -> None: ...

    async def set_checkpoint(
        self,
        provider: str,
        checkpoint: dict[str, Any],
        ttl_seconds: int | None = None,
    ) -> None: ...

    async def get_checkpoint(self, provider: str) -> dict[str, Any] | None: ...

    async def seen_recently(self, namespace: str, item_key: str, ttl_seconds: int = 3600) -> bool: ...


class RedisCache:
    """Async Redis client wrapper using redis.asyncio without ever logging credentials."""

    def __init__(self, config: RedisConfig | None = None) -> None:
        self._config = config or RedisConfig()
        self._client: aioredis.Redis | None = None

    @property
    def config(self) -> RedisConfig:
        return self._config

    @property
    def client(self) -> aioredis.Redis:
        if self._client is None:
            raise ConnectionError("RedisCache is not connected; call connect() first.")
        return self._client

    def masked_url(self) -> str:
        return self._config.masked_url()

    async def connect(self) -> None:
        if self._client is not None:
            return
        client = aioredis.from_url(
            self._config.url(),
            decode_responses=True,
            socket_timeout=self._config.socket_timeout_s,
            socket_connect_timeout=self._config.socket_timeout_s,
        )
        try:
            await client.ping()  # type: ignore[misc]
            self._client = client
            logger.info("Connected to Redis (%s)", self.masked_url())
        except Exception as exc:
            await client.aclose()
            self._client = None
            logger.error("Failed to connect to Redis (%s): %s", self.masked_url(), mask_sensitive_text(str(exc)))
            raise

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            logger.info("Closed Redis connection (%s)", self.masked_url())

    async def healthcheck(self) -> bool:
        if self._client is None:
            return False
        try:
            return bool(await self._client.ping())  # type: ignore[misc]
        except Exception as exc:
            logger.warning("Redis healthcheck failed (%s): %s", self.masked_url(), mask_sensitive_text(str(exc)))
            return False

    async def get_json(self, key: str) -> Any | None:
        raw = await self.client.get(key)
        if raw is None:
            return None
        return json.loads(raw)

    async def set_json(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        payload = json.dumps(value, default=str)
        if ttl_seconds is not None:
            await self.client.set(key, payload, ex=ttl_seconds)
        else:
            await self.client.set(key, payload)

    async def set_checkpoint(
        self,
        provider: str,
        checkpoint: dict[str, Any],
        ttl_seconds: int | None = None,
    ) -> None:
        await self.set_json(f"alpha_scalper:checkpoint:{provider}", checkpoint, ttl_seconds=ttl_seconds)

    async def get_checkpoint(self, provider: str) -> dict[str, Any] | None:
        data = await self.get_json(f"alpha_scalper:checkpoint:{provider}")
        if data is None:
            return None
        if not isinstance(data, dict):
            raise TypeError(f"Expected dict checkpoint for {provider}, got {type(data).__name__}")
        return data

    async def seen_recently(self, namespace: str, item_key: str, ttl_seconds: int = 3600) -> bool:
        """Return True if item_key was already seen within ttl_seconds; otherwise mark it and return False."""
        redis_key = f"alpha_scalper:seen:{namespace}:{item_key}"
        was_set = await self.client.set(redis_key, "1", ex=ttl_seconds, nx=True)
        return not bool(was_set)


class InMemoryRedisCache:
    """Deterministic in-memory RedisBackend fallback for unit tests."""

    def __init__(self) -> None:
        self._available: bool = True
        self._connected: bool = False
        self._store: dict[str, tuple[str, float | None]] = {}

    def set_available(self, available: bool) -> None:
        self._available = available

    def _ensure_available(self) -> None:
        if not self._available:
            raise ConnectionError("Redis unavailable")

    def _purge_if_expired(self, key: str) -> None:
        entry = self._store.get(key)
        if entry is None:
            return
        _, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            self._store.pop(key, None)

    def masked_url(self) -> str:
        return "redis://127.0.0.1:6379/0"

    async def connect(self) -> None:
        self._ensure_available()
        self._connected = True

    async def close(self) -> None:
        self._connected = False

    async def healthcheck(self) -> bool:
        return self._available

    async def get_json(self, key: str) -> Any | None:
        self._ensure_available()
        self._purge_if_expired(key)
        entry = self._store.get(key)
        if entry is None:
            return None
        return json.loads(entry[0])

    async def set_json(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        self._ensure_available()
        expires_at = (time.monotonic() + ttl_seconds) if ttl_seconds is not None else None
        self._store[key] = (json.dumps(value, default=str), expires_at)

    async def set_checkpoint(
        self,
        provider: str,
        checkpoint: dict[str, Any],
        ttl_seconds: int | None = None,
    ) -> None:
        await self.set_json(f"alpha_scalper:checkpoint:{provider}", checkpoint, ttl_seconds=ttl_seconds)

    async def get_checkpoint(self, provider: str) -> dict[str, Any] | None:
        data = await self.get_json(f"alpha_scalper:checkpoint:{provider}")
        if data is None:
            return None
        if not isinstance(data, dict):
            raise TypeError(f"Expected dict checkpoint for {provider}, got {type(data).__name__}")
        return data

    async def seen_recently(self, namespace: str, item_key: str, ttl_seconds: int = 3600) -> bool:
        self._ensure_available()
        redis_key = f"alpha_scalper:seen:{namespace}:{item_key}"
        self._purge_if_expired(redis_key)
        if redis_key in self._store:
            return True
        expires_at = time.monotonic() + ttl_seconds
        self._store[redis_key] = ("1", expires_at)
        return False
