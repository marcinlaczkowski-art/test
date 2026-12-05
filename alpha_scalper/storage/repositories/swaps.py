"""Repository for normalized `swap_events` preserving exact integers and dual trader fields."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from data.models import (
    CommitmentLevel,
    DataQualityFlag,
    IngestMode,
    MarketType,
    SwapEventModel,
    SwapSide,
)
from storage.postgres import InMemoryDatabase, StorageBackend
from storage.repositories._helpers import merge_swap_traders_in_db, to_opt_decimal, utc_row_dt

_SWAP_SELECT_COLS = """
    signature, event_key, mint, market_id, market_type, pool_address, program_id,
    instruction_type, side, quote_mint, quote_decimals, token_decimals,
    quote_amount_raw, quote_amount_ui, token_amount_raw, token_amount_ui,
    sol_equivalent_ui, price, price_in_sol, trader, trader_api, lp_fee_bps,
    protocol_fee_bps, ts_chain, ts_recv, availability_ts, slot,
    decoder_version, commitment, ingest_mode, data_quality
"""


def _row_to_swap_event(row: dict[str, Any]) -> SwapEventModel:
    quote_ui = to_opt_decimal(row["quote_amount_ui"])
    token_ui = to_opt_decimal(row["token_amount_ui"])
    price_dec = to_opt_decimal(row["price"])
    assert quote_ui is not None and token_ui is not None and price_dec is not None
    return SwapEventModel(
        signature=str(row["signature"]),
        event_key=str(row["event_key"]),
        mint=str(row["mint"]),
        market_id=str(row["market_id"]),
        market_type=MarketType(str(row["market_type"])),
        pool_address=str(row["pool_address"]),
        program_id=str(row["program_id"]),
        instruction_type=str(row["instruction_type"]),
        side=SwapSide(str(row["side"])),
        quote_mint=str(row["quote_mint"]),
        quote_decimals=int(row["quote_decimals"]),
        token_decimals=int(row["token_decimals"]),
        quote_amount_raw=int(row["quote_amount_raw"]),
        quote_amount_ui=quote_ui,
        token_amount_raw=int(row["token_amount_raw"]),
        token_amount_ui=token_ui,
        sol_equivalent_ui=to_opt_decimal(row["sol_equivalent_ui"]),
        price=price_dec,
        price_in_sol=to_opt_decimal(row["price_in_sol"]),
        trader=row["trader"],
        trader_api=row["trader_api"],
        lp_fee_bps=row["lp_fee_bps"],
        protocol_fee_bps=row["protocol_fee_bps"],
        ts_chain=utc_row_dt(row["ts_chain"]),
        ts_recv=utc_row_dt(row["ts_recv"]),
        availability_ts=utc_row_dt(row["availability_ts"]),
        slot=row["slot"],
        decoder_version=str(row["decoder_version"]),
        commitment=CommitmentLevel(str(row["commitment"])),
        ingest_mode=IngestMode(str(row["ingest_mode"])),
        data_quality=DataQualityFlag(str(row["data_quality"])),
    )


def _swap_params(swap: SwapEventModel) -> tuple[Any, ...]:
    return (
        swap.signature,
        swap.event_key,
        swap.mint,
        swap.market_id,
        swap.market_type.value,
        swap.pool_address,
        swap.program_id,
        swap.instruction_type,
        swap.side.value,
        swap.quote_mint,
        swap.quote_decimals,
        swap.token_decimals,
        swap.quote_amount_raw,
        swap.quote_amount_ui,
        swap.token_amount_raw,
        swap.token_amount_ui,
        swap.sol_equivalent_ui,
        swap.price,
        swap.price_in_sol,
        swap.trader,
        swap.trader_api,
        swap.lp_fee_bps,
        swap.protocol_fee_bps,
        swap.ts_chain,
        swap.ts_recv,
        swap.availability_ts,
        swap.slot,
        swap.decoder_version,
        swap.commitment.value,
        swap.ingest_mode.value,
        swap.data_quality.value,
    )


_INSERT_SWAP_SQL = """
    INSERT INTO swap_events (
        signature, event_key, mint, market_id, market_type, pool_address, program_id,
        instruction_type, side, quote_mint, quote_decimals, token_decimals,
        quote_amount_raw, quote_amount_ui, token_amount_raw, token_amount_ui,
        sol_equivalent_ui, price, price_in_sol, trader, trader_api, lp_fee_bps,
        protocol_fee_bps, ts_chain, ts_recv, availability_ts, slot,
        decoder_version, commitment, ingest_mode, data_quality
    ) VALUES (
        $1, $2, $3, $4, $5, $6, $7,
        $8, $9, $10, $11, $12,
        $13, $14, $15, $16,
        $17, $18, $19, $20, $21, $22,
        $23, $24, $25, $26, $27,
        $28, $29, $30, $31
    )
    ON CONFLICT (event_key, ts_recv) DO UPDATE SET
        trader = COALESCE(swap_events.trader, EXCLUDED.trader),
        trader_api = COALESCE(swap_events.trader_api, EXCLUDED.trader_api);
"""


class SwapRepository:
    """Persists and queries `swap_events` with market separation and trader merging."""

    def __init__(self, db: StorageBackend) -> None:
        self._db = db

    async def insert_swap(self, swap: SwapEventModel, *, merge_traders_on_conflict: bool = True) -> bool:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                existing_pk = self._db.swap_events_by_key.get(swap.event_key)
                if existing_pk is not None:
                    if merge_traders_on_conflict:
                        existing = self._db.swap_events[existing_pk]
                        self._db.swap_events[existing_pk] = existing.model_copy(
                            update={
                                "trader": existing.trader or swap.trader,
                                "trader_api": existing.trader_api or swap.trader_api,
                            }
                        )
                    return False
                pk = (swap.event_key, swap.ts_recv)
                self._db.swap_events[pk] = swap.model_copy(deep=True)
                self._db.swap_events_by_key[swap.event_key] = pk
                return True

        async with self._db.transaction() as conn:
            existing_row = await conn.fetchrow(
                "SELECT event_key, ts_recv FROM swap_events WHERE event_key = $1 LIMIT 1;",
                swap.event_key,
            )
            if existing_row is not None:
                if merge_traders_on_conflict and (swap.trader is not None or swap.trader_api is not None):
                    await conn.execute(
                        """
                        UPDATE swap_events
                        SET trader = COALESCE(trader, $2),
                            trader_api = COALESCE(trader_api, $3)
                        WHERE event_key = $1;
                        """,
                        swap.event_key,
                        swap.trader,
                        swap.trader_api,
                    )
                return False

            await conn.execute(_INSERT_SWAP_SQL, *_swap_params(swap))
            return True

    async def insert_swaps_batch(self, swaps: Sequence[SwapEventModel]) -> int:
        if not swaps:
            return 0
        inserted = 0
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                for swap in swaps:
                    existing_pk = self._db.swap_events_by_key.get(swap.event_key)
                    if existing_pk is not None:
                        existing = self._db.swap_events[existing_pk]
                        self._db.swap_events[existing_pk] = existing.model_copy(
                            update={
                                "trader": existing.trader or swap.trader,
                                "trader_api": existing.trader_api or swap.trader_api,
                            }
                        )
                    else:
                        pk = (swap.event_key, swap.ts_recv)
                        self._db.swap_events[pk] = swap.model_copy(deep=True)
                        self._db.swap_events_by_key[swap.event_key] = pk
                        inserted += 1
            return inserted

        async with self._db.transaction() as conn:
            for swap in swaps:
                existing_row = await conn.fetchrow(
                    "SELECT event_key FROM swap_events WHERE event_key = $1 LIMIT 1;",
                    swap.event_key,
                )
                if existing_row is not None:
                    if swap.trader is not None or swap.trader_api is not None:
                        await conn.execute(
                            """
                            UPDATE swap_events
                            SET trader = COALESCE(trader, $2),
                                trader_api = COALESCE(trader_api, $3)
                            WHERE event_key = $1;
                            """,
                            swap.event_key,
                            swap.trader,
                            swap.trader_api,
                        )
                else:
                    await conn.execute(_INSERT_SWAP_SQL, *_swap_params(swap))
                    inserted += 1
        return inserted

    async def merge_traders(
        self,
        event_key: str,
        *,
        trader: str | None = None,
        trader_api: str | None = None,
    ) -> bool:
        return await merge_swap_traders_in_db(
            self._db,
            event_key,
            trader=trader,
            trader_api=trader_api,
        )

    async def get_swap_by_event_key(self, event_key: str) -> SwapEventModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            pk = self._db.swap_events_by_key.get(event_key)
            if pk is None:
                return None
            return self._db.swap_events[pk].model_copy(deep=True)

        row = await self._db.fetchrow(
            f"SELECT {_SWAP_SELECT_COLS} FROM swap_events WHERE event_key = $1 LIMIT 1;",
            event_key,
        )
        return _row_to_swap_event(row) if row is not None else None

    async def query_swaps(
        self,
        *,
        mint: str | None = None,
        market_type: MarketType | None = None,
        market_id: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        order_desc: bool = False,
        limit: int = 1000,
    ) -> list[SwapEventModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = list(self._db.swap_events.values())
            if mint is not None:
                items = [s for s in items if s.mint == mint]
            if market_type is not None:
                items = [s for s in items if s.market_type == market_type]
            if market_id is not None:
                items = [s for s in items if s.market_id == market_id]
            if start_time is not None:
                items = [s for s in items if s.ts_recv >= start_time]
            if end_time is not None:
                items = [s for s in items if s.ts_recv <= end_time]
            items.sort(key=lambda s: s.ts_recv, reverse=order_desc)
            return [s.model_copy(deep=True) for s in items[:limit]]

        clauses: list[str] = []
        args: list[Any] = []
        if mint is not None:
            args.append(mint)
            clauses.append(f"mint = ${len(args)}")
        if market_type is not None:
            args.append(market_type.value)
            clauses.append(f"market_type = ${len(args)}")
        if market_id is not None:
            args.append(market_id)
            clauses.append(f"market_id = ${len(args)}")
        if start_time is not None:
            args.append(start_time)
            clauses.append(f"ts_recv >= ${len(args)}")
        if end_time is not None:
            args.append(end_time)
            clauses.append(f"ts_recv <= ${len(args)}")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_sql = "DESC" if order_desc else "ASC"
        args.append(limit)
        rows = await self._db.fetch(
            f"""
            SELECT {_SWAP_SELECT_COLS}
            FROM swap_events
            {where_sql}
            ORDER BY ts_recv {order_sql}
            LIMIT ${len(args)};
            """,
            *args,
        )
        return [_row_to_swap_event(r) for r in rows]
