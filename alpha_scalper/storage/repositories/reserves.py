"""Repository for `reserve_snapshots` hypertable."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from data.models import IngestMode, MarketType, ReserveSnapshotModel
from storage.postgres import InMemoryDatabase, StorageBackend
from storage.repositories._helpers import to_opt_decimal, to_opt_int, utc_row_dt

_RESERVE_SELECT_COLS = """
    market_id, market_type, mint, pool_address, slot, ts_chain, ts_recv,
    quote_mint, real_sol_reserves, virtual_sol_reserves, token_reserves,
    virtual_token_reserves, supply_raw, bonding_curve_progress_pct,
    is_non_standard_curve, snapshot_type, reconstruction_status,
    decoder_version, ingest_mode
"""


def _row_to_reserve_snapshot(row: dict[str, Any]) -> ReserveSnapshotModel:
    return ReserveSnapshotModel(
        market_id=str(row["market_id"]),
        market_type=MarketType(str(row["market_type"])),
        mint=str(row["mint"]),
        pool_address=str(row["pool_address"]),
        slot=row["slot"],
        ts_chain=utc_row_dt(row["ts_chain"]),
        ts_recv=utc_row_dt(row["ts_recv"]),
        quote_mint=str(row["quote_mint"]),
        real_sol_reserves=to_opt_int(row["real_sol_reserves"]),
        virtual_sol_reserves=to_opt_int(row["virtual_sol_reserves"]),
        token_reserves=int(row["token_reserves"]),
        virtual_token_reserves=to_opt_int(row["virtual_token_reserves"]),
        supply_raw=to_opt_int(row["supply_raw"]),
        bonding_curve_progress_pct=to_opt_decimal(row["bonding_curve_progress_pct"]),
        is_non_standard_curve=bool(row["is_non_standard_curve"]),
        snapshot_type=str(row["snapshot_type"]),
        reconstruction_status=str(row["reconstruction_status"]),
        decoder_version=str(row["decoder_version"]),
        ingest_mode=IngestMode(str(row["ingest_mode"])),
    )


def _reserve_params(snap: ReserveSnapshotModel) -> tuple[Any, ...]:
    return (
        snap.market_id,
        snap.market_type.value,
        snap.mint,
        snap.pool_address,
        snap.slot,
        snap.ts_chain,
        snap.ts_recv,
        snap.quote_mint,
        snap.real_sol_reserves,
        snap.virtual_sol_reserves,
        snap.token_reserves,
        snap.virtual_token_reserves,
        snap.supply_raw,
        snap.bonding_curve_progress_pct,
        snap.is_non_standard_curve,
        snap.snapshot_type,
        snap.reconstruction_status,
        snap.decoder_version,
        snap.ingest_mode.value,
    )


_INSERT_RESERVE_SQL = """
    INSERT INTO reserve_snapshots (
        market_id, market_type, mint, pool_address, slot, ts_chain, ts_recv,
        quote_mint, real_sol_reserves, virtual_sol_reserves, token_reserves,
        virtual_token_reserves, supply_raw, bonding_curve_progress_pct,
        is_non_standard_curve, snapshot_type, reconstruction_status,
        decoder_version, ingest_mode
    ) VALUES (
        $1, $2, $3, $4, $5, $6, $7,
        $8, $9, $10, $11,
        $12, $13, $14,
        $15, $16, $17,
        $18, $19
    );
"""


class ReserveRepository:
    """Persists and queries `reserve_snapshots` preserving exact integer reserves."""

    def __init__(self, db: StorageBackend) -> None:
        self._db = db

    async def insert_snapshot(self, snapshot: ReserveSnapshotModel) -> None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                self._db.reserve_snapshots.append(snapshot.model_copy(deep=True))
            return

        await self._db.execute(_INSERT_RESERVE_SQL, *_reserve_params(snapshot))

    async def insert_snapshots_batch(self, snapshots: Sequence[ReserveSnapshotModel]) -> int:
        if not snapshots:
            return 0
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                for snap in snapshots:
                    self._db.reserve_snapshots.append(snap.model_copy(deep=True))
            return len(snapshots)

        await self._db.executemany(_INSERT_RESERVE_SQL, [_reserve_params(s) for s in snapshots])
        return len(snapshots)

    async def get_snapshots(
        self,
        mint: str,
        *,
        market_type: MarketType | None = None,
        market_id: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        order_desc: bool = False,
        limit: int = 1000,
    ) -> list[ReserveSnapshotModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = [s for s in self._db.reserve_snapshots if s.mint == mint]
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

        clauses = ["mint = $1"]
        args: list[Any] = [mint]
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

        where_sql = f"WHERE {' AND '.join(clauses)}"
        order_sql = "DESC" if order_desc else "ASC"
        args.append(limit)
        rows = await self._db.fetch(
            f"""
            SELECT {_RESERVE_SELECT_COLS}
            FROM reserve_snapshots
            {where_sql}
            ORDER BY ts_recv {order_sql}
            LIMIT ${len(args)};
            """,
            *args,
        )
        return [_row_to_reserve_snapshot(r) for r in rows]

    async def get_latest_snapshot(
        self,
        mint: str,
        *,
        market_type: MarketType | None = None,
        market_id: str | None = None,
    ) -> ReserveSnapshotModel | None:
        results = await self.get_snapshots(
            mint,
            market_type=market_type,
            market_id=market_id,
            order_desc=True,
            limit=1,
        )
        return results[0] if results else None
