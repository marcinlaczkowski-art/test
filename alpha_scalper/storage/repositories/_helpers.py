"""Shared conversion and query helpers for PostgreSQL / InMemory storage repositories."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from data.models import ensure_utc
from storage.postgres import InMemoryDatabase, StorageBackend


def decode_jsonb(value: Any) -> dict[str, Any]:
    """Decode an asyncpg JSONB column (str or dict) into a Python dict."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        parsed = json.loads(value)
        return dict(parsed) if isinstance(parsed, dict) else {"value": parsed}
    raise TypeError(f"Expected JSONB str or dict, got {type(value).__name__}")


def encode_jsonb(value: dict[str, Any]) -> str:
    """Serialize a dict to JSON text for asyncpg JSONB parameters."""
    return json.dumps(value, default=str)


def to_opt_int(value: Any) -> int | None:
    """Convert numeric/int SQL column to exact Python int or None."""
    if value is None:
        return None
    return int(value)


def to_opt_decimal(value: Any) -> Decimal | None:
    """Convert numeric/Decimal SQL column to exact Python Decimal or None."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def utc_row_dt(value: Any) -> Any:
    """Normalize DB datetime column to timezone-aware UTC."""
    if value is None:
        return None
    return ensure_utc(value)


async def merge_swap_traders_in_db(
    db: StorageBackend,
    event_key: str,
    *,
    trader: str | None = None,
    trader_api: str | None = None,
) -> bool:
    """Fill missing `trader` / `trader_api` on an existing canonical swap row without overwriting."""
    if trader is None and trader_api is None:
        return False

    if isinstance(db, InMemoryDatabase):
        db.ensure_available()
        async with db.lock:
            pk = db.swap_events_by_key.get(event_key)
            if pk is None:
                return False
            existing = db.swap_events.get(pk)
            if existing is None:
                return False
            db.swap_events[pk] = existing.model_copy(
                update={
                    "trader": existing.trader or trader,
                    "trader_api": existing.trader_api or trader_api,
                }
            )
            return True

    res = await db.execute(
        """
        UPDATE swap_events
        SET trader = COALESCE(trader, $2::TEXT),
            trader_api = COALESCE(trader_api, $3::TEXT)
        WHERE event_key = $1::TEXT
          AND (
                (trader IS NULL AND $2::TEXT IS NOT NULL)
             OR (trader_api IS NULL AND $3::TEXT IS NOT NULL)
          );
        """,
        event_key,
        trader,
        trader_api,
    )
    return not res.endswith(" 0")
