"""Shared pytest fixtures and deterministic Solana test helpers for ALPHA SCALPER V2.1 Stage 0."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

ALPHA_SCALPER_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = ALPHA_SCALPER_ROOT.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

if str(ALPHA_SCALPER_ROOT) not in sys.path:
    sys.path.insert(0, str(ALPHA_SCALPER_ROOT))

from config.settings import Settings, get_settings  # noqa: E402
from data.program_registry import b58encode  # noqa: E402
from storage.postgres import InMemoryDatabase  # noqa: E402
from storage.redis_cache import InMemoryRedisCache  # noqa: E402


def make_pubkey(seed: str) -> str:
    """Derive a deterministic valid 32-byte Base58 Solana public key."""
    return b58encode(hashlib.sha256(seed.encode("utf-8")).digest())


def make_signature(seed: str) -> str:
    """Derive a deterministic 88-char Base58 Solana transaction signature."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return b58encode(digest + digest)[:88]


@pytest.fixture
def isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    """Provide isolated Stage 0 Settings writing all runtime directories into `tmp_path`."""
    spool_dir = tmp_path / "spool"
    research_dir = tmp_path / "research"
    export_dir = tmp_path / "exports"
    log_dir = tmp_path / "logs"

    monkeypatch.setenv("TRADING_ENABLED", "false")
    monkeypatch.setenv("SIGNING_ENABLED", "false")
    monkeypatch.setenv("COLLECTOR_MODE", "MOCK")
    monkeypatch.setenv("SPOOL_DIR", str(spool_dir))
    monkeypatch.setenv("RESEARCH_OUTPUT_DIR", str(research_dir))
    monkeypatch.setenv("EXPORT_DIR", str(export_dir))
    monkeypatch.setenv("LOG_DIR", str(log_dir))
    monkeypatch.setenv("MIN_FREE_DISK_MB", "128")

    get_settings.cache_clear()
    settings = get_settings()
    yield settings
    get_settings.cache_clear()


@pytest.fixture
async def in_memory_db() -> AsyncIterator[InMemoryDatabase]:
    """Provide a connected deterministic InMemoryDatabase."""
    db = InMemoryDatabase()
    await db.connect()
    yield db
    await db.close()


@pytest.fixture
async def in_memory_redis() -> AsyncIterator[InMemoryRedisCache]:
    """Provide a connected deterministic InMemoryRedisCache."""
    cache = InMemoryRedisCache()
    await cache.connect()
    yield cache
    await cache.close()


@pytest.fixture
def real_migration_samples() -> list[dict[str, Any]]:
    """Load the 25 real wild PumpSwap migration trade samples from fixtures."""
    path = FIXTURES_DIR / "real_migration_samples.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data
