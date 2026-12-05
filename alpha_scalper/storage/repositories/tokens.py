"""Repository for `tokens`, `market_instances`, `market_lifecycle_events`, and `program_versions`."""

from __future__ import annotations

from typing import Any

from data.models import (
    IngestMode,
    MarketInstanceModel,
    MarketLifecycleEventModel,
    MarketState,
    MarketType,
    ProgramVersionModel,
    TokenModel,
    VerificationStatus,
)
from storage.postgres import InMemoryDatabase, StorageBackend
from storage.repositories._helpers import to_opt_decimal, utc_row_dt


def _row_to_token(row: dict[str, Any]) -> TokenModel:
    return TokenModel(
        mint=str(row["mint"]),
        creator=row["creator"],
        name=row["name"],
        symbol=row["symbol"],
        decimals=int(row["decimals"]),
        token_program=row["token_program"],
        creation_signature=row["creation_signature"],
        created_at_chain=utc_row_dt(row["created_at_chain"]),
        first_seen_recv=utc_row_dt(row["first_seen_recv"]),
        metadata_uri=row["metadata_uri"],
        token_version=str(row["token_version"]),
        current_market_state=MarketState(str(row["current_market_state"])),
        reached_20pct_curve=bool(row["reached_20pct_curve"]),
        is_non_standard_curve=bool(row["is_non_standard_curve"]),
    )


def _row_to_market_instance(row: dict[str, Any]) -> MarketInstanceModel:
    return MarketInstanceModel(
        market_id=str(row["market_id"]),
        mint=str(row["mint"]),
        market_type=MarketType(str(row["market_type"])),
        pool_address=row["pool_address"],
        bonding_curve_address=row["bonding_curve_address"],
        base_mint=str(row["base_mint"]),
        quote_mint=str(row["quote_mint"]),
        start_slot=row["start_slot"],
        end_slot=row["end_slot"],
        start_time=utc_row_dt(row["start_time"]),
        end_time=utc_row_dt(row["end_time"]),
        status=str(row["status"]),
        program_version=str(row["program_version"]),
        is_verified_pool=bool(row["is_verified_pool"]),
    )


def _row_to_lifecycle_event(row: dict[str, Any]) -> MarketLifecycleEventModel:
    return MarketLifecycleEventModel(
        mint=str(row["mint"]),
        old_state=MarketState(str(row["old_state"])),
        new_state=MarketState(str(row["new_state"])),
        slot=row["slot"],
        ts_chain=utc_row_dt(row["ts_chain"]),
        ts_recv=utc_row_dt(row["ts_recv"]),
        reason=str(row["reason"]),
        migration_signature=row["migration_signature"],
        bonding_curve_progress_pct=to_opt_decimal(row["bonding_curve_progress_pct"]),
        ingest_mode=IngestMode(str(row["ingest_mode"])),
    )


def _row_to_program_version(row: dict[str, Any]) -> ProgramVersionModel:
    return ProgramVersionModel(
        program_id=str(row["program_id"]),
        version=str(row["version"]),
        idl_hash=str(row["idl_hash"]),
        effective_from=utc_row_dt(row["effective_from"]),
        effective_to=utc_row_dt(row["effective_to"]),
        verified_at=utc_row_dt(row["verified_at"]),
        source_documentation=str(row["source_documentation"]),
        decoder_status=VerificationStatus(str(row["decoder_status"])),
    )


class TokenRepository:
    """Manages token metadata, market instances, lifecycle transitions, and program versions."""

    def __init__(self, db: StorageBackend) -> None:
        self._db = db

    async def upsert_token(self, token: TokenModel) -> TokenModel:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                existing = self._db.tokens.get(token.mint)
                if existing is None:
                    stored = token.model_copy(deep=True)
                else:
                    next_state = (
                        token.current_market_state
                        if token.current_market_state != MarketState.UNKNOWN
                        else existing.current_market_state
                    )
                    stored = existing.model_copy(
                        update={
                            "creator": token.creator or existing.creator,
                            "name": token.name or existing.name,
                            "symbol": token.symbol or existing.symbol,
                            "decimals": token.decimals if token.decimals != 6 else existing.decimals,
                            "token_program": token.token_program or existing.token_program,
                            "creation_signature": token.creation_signature or existing.creation_signature,
                            "created_at_chain": token.created_at_chain or existing.created_at_chain,
                            "first_seen_recv": min(existing.first_seen_recv, token.first_seen_recv),
                            "metadata_uri": token.metadata_uri or existing.metadata_uri,
                            "token_version": token.token_version or existing.token_version,
                            "current_market_state": next_state,
                            "reached_20pct_curve": existing.reached_20pct_curve or token.reached_20pct_curve,
                            "is_non_standard_curve": (
                                existing.is_non_standard_curve or token.is_non_standard_curve
                            ),
                        }
                    )
                self._db.tokens[token.mint] = stored
                return stored.model_copy(deep=True)

        row = await self._db.fetchrow(
            """
            INSERT INTO tokens (
                mint, creator, name, symbol, decimals, token_program,
                creation_signature, created_at_chain, first_seen_recv,
                metadata_uri, token_version, current_market_state,
                reached_20pct_curve, is_non_standard_curve
            ) VALUES (
                $1, $2, $3, $4, $5, $6,
                $7, $8, $9,
                $10, $11, $12,
                $13, $14
            )
            ON CONFLICT (mint) DO UPDATE SET
                creator = COALESCE(EXCLUDED.creator, tokens.creator),
                name = COALESCE(EXCLUDED.name, tokens.name),
                symbol = COALESCE(EXCLUDED.symbol, tokens.symbol),
                decimals = CASE
                    WHEN EXCLUDED.decimals <> 6 THEN EXCLUDED.decimals
                    ELSE tokens.decimals
                END,
                token_program = COALESCE(EXCLUDED.token_program, tokens.token_program),
                creation_signature = COALESCE(EXCLUDED.creation_signature, tokens.creation_signature),
                created_at_chain = COALESCE(EXCLUDED.created_at_chain, tokens.created_at_chain),
                first_seen_recv = LEAST(tokens.first_seen_recv, EXCLUDED.first_seen_recv),
                metadata_uri = COALESCE(EXCLUDED.metadata_uri, tokens.metadata_uri),
                token_version = COALESCE(NULLIF(EXCLUDED.token_version, ''), tokens.token_version),
                current_market_state = CASE
                    WHEN EXCLUDED.current_market_state <> 'UNKNOWN' THEN EXCLUDED.current_market_state
                    ELSE tokens.current_market_state
                END,
                reached_20pct_curve = tokens.reached_20pct_curve OR EXCLUDED.reached_20pct_curve,
                is_non_standard_curve = tokens.is_non_standard_curve OR EXCLUDED.is_non_standard_curve
            RETURNING mint, creator, name, symbol, decimals, token_program,
                      creation_signature, created_at_chain, first_seen_recv,
                      metadata_uri, token_version, current_market_state,
                      reached_20pct_curve, is_non_standard_curve;
            """,
            token.mint,
            token.creator,
            token.name,
            token.symbol,
            token.decimals,
            token.token_program,
            token.creation_signature,
            token.created_at_chain,
            token.first_seen_recv,
            token.metadata_uri,
            token.token_version,
            token.current_market_state.value,
            token.reached_20pct_curve,
            token.is_non_standard_curve,
        )
        assert row is not None
        return _row_to_token(row)

    async def get_token(self, mint: str) -> TokenModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            tok = self._db.tokens.get(mint)
            return tok.model_copy(deep=True) if tok is not None else None

        row = await self._db.fetchrow(
            """
            SELECT mint, creator, name, symbol, decimals, token_program,
                   creation_signature, created_at_chain, first_seen_recv,
                   metadata_uri, token_version, current_market_state,
                   reached_20pct_curve, is_non_standard_curve
            FROM tokens
            WHERE mint = $1;
            """,
            mint,
        )
        return _row_to_token(row) if row is not None else None

    async def list_tokens_by_state(self, state: MarketState, limit: int = 500) -> list[TokenModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = [
                t.model_copy(deep=True)
                for t in self._db.tokens.values()
                if t.current_market_state == state
            ]
            items.sort(key=lambda t: t.first_seen_recv)
            return items[:limit]

        rows = await self._db.fetch(
            """
            SELECT mint, creator, name, symbol, decimals, token_program,
                   creation_signature, created_at_chain, first_seen_recv,
                   metadata_uri, token_version, current_market_state,
                   reached_20pct_curve, is_non_standard_curve
            FROM tokens
            WHERE current_market_state = $1
            ORDER BY first_seen_recv ASC
            LIMIT $2;
            """,
            state.value,
            limit,
        )
        return [_row_to_token(r) for r in rows]

    async def update_token_state(
        self,
        mint: str,
        new_state: MarketState,
        *,
        reached_20pct_curve: bool | None = None,
        is_non_standard_curve: bool | None = None,
    ) -> TokenModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                existing = self._db.tokens.get(mint)
                if existing is None:
                    return None
                updates: dict[str, Any] = {"current_market_state": new_state}
                if reached_20pct_curve is not None:
                    updates["reached_20pct_curve"] = existing.reached_20pct_curve or reached_20pct_curve
                if is_non_standard_curve is not None:
                    updates["is_non_standard_curve"] = (
                        existing.is_non_standard_curve or is_non_standard_curve
                    )
                updated = existing.model_copy(update=updates)
                self._db.tokens[mint] = updated
                return updated.model_copy(deep=True)

        row = await self._db.fetchrow(
            """
            UPDATE tokens
            SET current_market_state = $2,
                reached_20pct_curve = CASE
                    WHEN $3::boolean IS NOT NULL THEN reached_20pct_curve OR $3::boolean
                    ELSE reached_20pct_curve
                END,
                is_non_standard_curve = CASE
                    WHEN $4::boolean IS NOT NULL THEN is_non_standard_curve OR $4::boolean
                    ELSE is_non_standard_curve
                END
            WHERE mint = $1
            RETURNING mint, creator, name, symbol, decimals, token_program,
                      creation_signature, created_at_chain, first_seen_recv,
                      metadata_uri, token_version, current_market_state,
                      reached_20pct_curve, is_non_standard_curve;
            """,
            mint,
            new_state.value,
            reached_20pct_curve,
            is_non_standard_curve,
        )
        return _row_to_token(row) if row is not None else None

    async def upsert_market_instance(self, market: MarketInstanceModel) -> MarketInstanceModel:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                existing = self._db.market_instances.get(market.market_id)
                if existing is None:
                    stored = market.model_copy(deep=True)
                else:
                    stored = existing.model_copy(
                        update={
                            "pool_address": market.pool_address or existing.pool_address,
                            "bonding_curve_address": (
                                market.bonding_curve_address or existing.bonding_curve_address
                            ),
                            "start_slot": (
                                min(existing.start_slot, market.start_slot)
                                if existing.start_slot is not None and market.start_slot is not None
                                else (market.start_slot or existing.start_slot)
                            ),
                            "end_slot": market.end_slot or existing.end_slot,
                            "start_time": min(existing.start_time, market.start_time),
                            "end_time": market.end_time or existing.end_time,
                            "status": market.status,
                            "program_version": market.program_version,
                            "is_verified_pool": market.is_verified_pool,
                        }
                    )
                self._db.market_instances[market.market_id] = stored
                return stored.model_copy(deep=True)

        row = await self._db.fetchrow(
            """
            INSERT INTO market_instances (
                market_id, mint, market_type, pool_address, bonding_curve_address,
                base_mint, quote_mint, start_slot, end_slot, start_time, end_time,
                status, program_version, is_verified_pool
            ) VALUES (
                $1, $2, $3, $4, $5,
                $6, $7, $8, $9, $10, $11,
                $12, $13, $14
            )
            ON CONFLICT (market_id) DO UPDATE SET
                pool_address = COALESCE(EXCLUDED.pool_address, market_instances.pool_address),
                bonding_curve_address = COALESCE(
                    EXCLUDED.bonding_curve_address, market_instances.bonding_curve_address
                ),
                start_slot = LEAST(market_instances.start_slot, EXCLUDED.start_slot),
                end_slot = COALESCE(EXCLUDED.end_slot, market_instances.end_slot),
                start_time = LEAST(market_instances.start_time, EXCLUDED.start_time),
                end_time = COALESCE(EXCLUDED.end_time, market_instances.end_time),
                status = EXCLUDED.status,
                program_version = EXCLUDED.program_version,
                is_verified_pool = EXCLUDED.is_verified_pool
            RETURNING market_id, mint, market_type, pool_address, bonding_curve_address,
                      base_mint, quote_mint, start_slot, end_slot, start_time, end_time,
                      status, program_version, is_verified_pool;
            """,
            market.market_id,
            market.mint,
            market.market_type.value,
            market.pool_address,
            market.bonding_curve_address,
            market.base_mint,
            market.quote_mint,
            market.start_slot,
            market.end_slot,
            market.start_time,
            market.end_time,
            market.status,
            market.program_version,
            market.is_verified_pool,
        )
        assert row is not None
        return _row_to_market_instance(row)

    async def get_market_instance(self, market_id: str) -> MarketInstanceModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            item = self._db.market_instances.get(market_id)
            return item.model_copy(deep=True) if item is not None else None

        row = await self._db.fetchrow(
            """
            SELECT market_id, mint, market_type, pool_address, bonding_curve_address,
                   base_mint, quote_mint, start_slot, end_slot, start_time, end_time,
                   status, program_version, is_verified_pool
            FROM market_instances
            WHERE market_id = $1;
            """,
            market_id,
        )
        return _row_to_market_instance(row) if row is not None else None

    async def get_markets_for_mint(
        self,
        mint: str,
        *,
        market_type: MarketType | None = None,
    ) -> list[MarketInstanceModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = [
                m.model_copy(deep=True)
                for m in self._db.market_instances.values()
                if m.mint == mint and (market_type is None or m.market_type == market_type)
            ]
            items.sort(key=lambda m: m.start_time)
            return items

        if market_type is not None:
            rows = await self._db.fetch(
                """
                SELECT market_id, mint, market_type, pool_address, bonding_curve_address,
                       base_mint, quote_mint, start_slot, end_slot, start_time, end_time,
                       status, program_version, is_verified_pool
                FROM market_instances
                WHERE mint = $1 AND market_type = $2
                ORDER BY start_time ASC;
                """,
                mint,
                market_type.value,
            )
        else:
            rows = await self._db.fetch(
                """
                SELECT market_id, mint, market_type, pool_address, bonding_curve_address,
                       base_mint, quote_mint, start_slot, end_slot, start_time, end_time,
                       status, program_version, is_verified_pool
                FROM market_instances
                WHERE mint = $1
                ORDER BY start_time ASC;
                """,
                mint,
            )
        return [_row_to_market_instance(r) for r in rows]

    async def insert_lifecycle_event(self, event: MarketLifecycleEventModel) -> None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                self._db.market_lifecycle_events.append(event.model_copy(deep=True))
            return

        await self._db.execute(
            """
            INSERT INTO market_lifecycle_events (
                mint, old_state, new_state, slot, ts_chain, ts_recv,
                reason, migration_signature, bonding_curve_progress_pct, ingest_mode
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10);
            """,
            event.mint,
            event.old_state.value,
            event.new_state.value,
            event.slot,
            event.ts_chain,
            event.ts_recv,
            event.reason,
            event.migration_signature,
            event.bonding_curve_progress_pct,
            event.ingest_mode.value,
        )

    async def get_lifecycle_events(self, mint: str) -> list[MarketLifecycleEventModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = [
                e.model_copy(deep=True)
                for e in self._db.market_lifecycle_events
                if e.mint == mint
            ]
            items.sort(key=lambda e: e.ts_recv)
            return items

        rows = await self._db.fetch(
            """
            SELECT mint, old_state, new_state, slot, ts_chain, ts_recv,
                   reason, migration_signature, bonding_curve_progress_pct, ingest_mode
            FROM market_lifecycle_events
            WHERE mint = $1
            ORDER BY ts_recv ASC;
            """,
            mint,
        )
        return [_row_to_lifecycle_event(r) for r in rows]

    async def upsert_program_version(self, pv: ProgramVersionModel) -> ProgramVersionModel:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            async with self._db.lock:
                stored = pv.model_copy(deep=True)
                self._db.program_versions[(pv.program_id, pv.version)] = stored
                return stored.model_copy(deep=True)

        row = await self._db.fetchrow(
            """
            INSERT INTO program_versions (
                program_id, version, idl_hash, effective_from, effective_to,
                verified_at, source_documentation, decoder_status
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (program_id, version) DO UPDATE SET
                idl_hash = EXCLUDED.idl_hash,
                effective_from = EXCLUDED.effective_from,
                effective_to = EXCLUDED.effective_to,
                verified_at = EXCLUDED.verified_at,
                source_documentation = EXCLUDED.source_documentation,
                decoder_status = EXCLUDED.decoder_status
            RETURNING program_id, version, idl_hash, effective_from, effective_to,
                      verified_at, source_documentation, decoder_status;
            """,
            pv.program_id,
            pv.version,
            pv.idl_hash,
            pv.effective_from,
            pv.effective_to,
            pv.verified_at,
            pv.source_documentation,
            pv.decoder_status.value,
        )
        assert row is not None
        return _row_to_program_version(row)

    async def get_program_version(self, program_id: str, version: str) -> ProgramVersionModel | None:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            pv = self._db.program_versions.get((program_id, version))
            return pv.model_copy(deep=True) if pv is not None else None

        row = await self._db.fetchrow(
            """
            SELECT program_id, version, idl_hash, effective_from, effective_to,
                   verified_at, source_documentation, decoder_status
            FROM program_versions
            WHERE program_id = $1 AND version = $2;
            """,
            program_id,
            version,
        )
        return _row_to_program_version(row) if row is not None else None

    async def list_program_versions(self, program_id: str | None = None) -> list[ProgramVersionModel]:
        if isinstance(self._db, InMemoryDatabase):
            self._db.ensure_available()
            items = [
                pv.model_copy(deep=True)
                for pv in self._db.program_versions.values()
                if program_id is None or pv.program_id == program_id
            ]
            items.sort(key=lambda pv: pv.effective_from)
            return items

        if program_id is not None:
            rows = await self._db.fetch(
                """
                SELECT program_id, version, idl_hash, effective_from, effective_to,
                       verified_at, source_documentation, decoder_status
                FROM program_versions
                WHERE program_id = $1
                ORDER BY effective_from ASC;
                """,
                program_id,
            )
        else:
            rows = await self._db.fetch(
                """
                SELECT program_id, version, idl_hash, effective_from, effective_to,
                       verified_at, source_documentation, decoder_status
                FROM program_versions
                ORDER BY effective_from ASC;
                """
            )
        return [_row_to_program_version(r) for r in rows]
