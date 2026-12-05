"""Token & Market lifecycle state machine (Section 6.4 & Section 7).

Key invariants:
1. Tokens are observed from creation (0% curve progress); the 20% threshold is an
   analytic milestone (`reached_20pct_curve=True`), NEVER a collection filter.
2. Bonding Curve (`bc:<mint>`) and PumpSwap (`pumpswap:<pool>`) are strictly separate
   `MarketInstanceModel` entities — migrating closes the bonding curve market and opens
   a distinct AMM market instance.
3. Inactive tokens transition to `MarketState.INACTIVE` after `inactivity_timeout_s`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from config.settings import LifecycleConfig
from data.models import (
    IngestMode,
    MarketInstanceModel,
    MarketLifecycleEventModel,
    MarketState,
    MarketType,
    ReserveSnapshotModel,
    SwapEventModel,
    TokenModel,
)
from data.program_registry import WSOL_MINT, derive_bonding_curve_pda


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class TokenLifecycleState:
    """In-memory lifecycle record for one token mint and its separate market instances."""

    token: TokenModel
    markets: dict[str, MarketInstanceModel] = field(default_factory=dict)
    active_market_id: str | None = None
    last_activity_at: datetime = field(default_factory=_utc_now)
    last_slot: int | None = None
    latest_progress_pct: Decimal | None = None
    lifecycle_events: list[MarketLifecycleEventModel] = field(default_factory=list)


class LifecycleManager:
    """Tracks token creation, 20% analytic milestone, migration, and inactivity."""

    def __init__(self, config: LifecycleConfig | None = None) -> None:
        self.config = config or LifecycleConfig()
        self._tokens: dict[str, TokenLifecycleState] = {}

    def get_state(self, mint: str) -> TokenLifecycleState | None:
        return self._tokens.get(mint)

    def all_tokens(self) -> list[TokenModel]:
        return [st.token for st in self._tokens.values()]

    def all_markets(self) -> list[MarketInstanceModel]:
        out: list[MarketInstanceModel] = []
        for st in self._tokens.values():
            out.extend(st.markets.values())
        return out

    def _ensure_token_record(
        self,
        mint: str,
        *,
        ts_recv: datetime,
        ts_chain: datetime | None = None,
        creator: str | None = None,
        creation_signature: str | None = None,
        decimals: int = 6,
        name: str | None = None,
        symbol: str | None = None,
        initial_state: MarketState = MarketState.UNKNOWN,
    ) -> TokenLifecycleState:
        st = self._tokens.get(mint)
        if st is None:
            token = TokenModel(
                mint=mint,
                creator=creator,
                name=name,
                symbol=symbol,
                decimals=decimals,
                creation_signature=creation_signature,
                created_at_chain=ts_chain,
                first_seen_recv=ts_recv,
                current_market_state=initial_state,
            )
            st = TokenLifecycleState(token=token, last_activity_at=ts_recv)
            self._tokens[mint] = st
        else:
            if creator and not st.token.creator:
                st.token.creator = creator
            if creation_signature and not st.token.creation_signature:
                st.token.creation_signature = creation_signature
            if ts_chain and not st.token.created_at_chain:
                st.token.created_at_chain = ts_chain
            if name and not st.token.name:
                st.token.name = name
            if symbol and not st.token.symbol:
                st.token.symbol = symbol
        return st

    def on_token_created(
        self,
        mint: str,
        *,
        ts_recv: datetime | None = None,
        ts_chain: datetime | None = None,
        slot: int | None = None,
        creator: str | None = None,
        creation_signature: str | None = None,
        name: str | None = None,
        symbol: str | None = None,
        decimals: int = 6,
        bonding_curve_address: str | None = None,
        ingest_mode: IngestMode = IngestMode.LIVE,
    ) -> tuple[TokenModel, MarketInstanceModel, list[MarketLifecycleEventModel]]:
        """Register a newly created token from 0% curve progress (never filtered)."""
        recv = ts_recv or _utc_now()
        st = self._ensure_token_record(
            mint,
            ts_recv=recv,
            ts_chain=ts_chain,
            creator=creator,
            creation_signature=creation_signature,
            decimals=decimals,
            name=name,
            symbol=symbol,
            initial_state=MarketState.UNKNOWN,
        )
        old_state = st.token.current_market_state
        events: list[MarketLifecycleEventModel] = []

        bc_market_id = f"bc:{mint}"
        bc_market = st.markets.get(bc_market_id)
        if bc_market is None:
            bc_addr: str | None
            try:
                bc_addr = bonding_curve_address or derive_bonding_curve_pda(mint)
            except ValueError:
                bc_addr = bonding_curve_address
            bc_market = MarketInstanceModel(
                market_id=bc_market_id,
                mint=mint,
                market_type=MarketType.PUMP_BONDING_CURVE,
                pool_address=bc_addr,
                bonding_curve_address=bc_addr,
                base_mint=mint,
                quote_mint=WSOL_MINT,
                start_slot=slot,
                start_time=ts_chain or recv,
                status="ACTIVE",
                is_verified_pool=True,
            )
            st.markets[bc_market_id] = bc_market
            st.active_market_id = bc_market_id

        if old_state == MarketState.UNKNOWN:
            st.token.current_market_state = MarketState.BONDING_CURVE
            ev = MarketLifecycleEventModel(
                mint=mint,
                old_state=MarketState.UNKNOWN,
                new_state=MarketState.BONDING_CURVE,
                slot=slot,
                ts_chain=ts_chain,
                ts_recv=recv,
                reason="TOKEN_CREATED_OBSERVED_FROM_0PCT",
                bonding_curve_progress_pct=Decimal("0"),
                ingest_mode=ingest_mode,
            )
            events.append(ev)
            st.lifecycle_events.append(ev)

        st.last_activity_at = recv
        if slot is not None:
            st.last_slot = slot
        return st.token, bc_market, events

    def on_bonding_curve_update(
        self,
        mint: str,
        snapshot: ReserveSnapshotModel,
        *,
        complete: bool = False,
        pool_address: str | None = None,
        migration_signature: str | None = None,
    ) -> list[MarketLifecycleEventModel]:
        """Update curve progress, flag analytic 20% milestone, and detect completion."""
        st = self._ensure_token_record(
            mint,
            ts_recv=snapshot.ts_recv,
            ts_chain=snapshot.ts_chain,
            initial_state=MarketState.UNKNOWN,
        )
        events: list[MarketLifecycleEventModel] = []

        bc_market_id = f"bc:{mint}"
        if bc_market_id not in st.markets:
            bc_market = MarketInstanceModel(
                market_id=bc_market_id,
                mint=mint,
                market_type=snapshot.market_type,
                pool_address=snapshot.pool_address,
                bonding_curve_address=snapshot.pool_address,
                base_mint=mint,
                quote_mint=snapshot.quote_mint,
                start_slot=snapshot.slot,
                start_time=snapshot.ts_chain or snapshot.ts_recv,
                status="ACTIVE",
                is_verified_pool=not snapshot.is_non_standard_curve,
            )
            st.markets[bc_market_id] = bc_market
            if st.active_market_id is None:
                st.active_market_id = bc_market_id
        else:
            bc_market = st.markets[bc_market_id]
            if snapshot.is_non_standard_curve:
                bc_market.market_type = MarketType.PUMP_NON_STANDARD_CURVE
                bc_market.is_verified_pool = False

        if snapshot.is_non_standard_curve:
            st.token.is_non_standard_curve = True

        if st.token.current_market_state == MarketState.UNKNOWN:
            st.token.current_market_state = MarketState.BONDING_CURVE
            ev_init = MarketLifecycleEventModel(
                mint=mint,
                old_state=MarketState.UNKNOWN,
                new_state=MarketState.BONDING_CURVE,
                slot=snapshot.slot,
                ts_chain=snapshot.ts_chain,
                ts_recv=snapshot.ts_recv,
                reason="BONDING_CURVE_FIRST_SEEN",
                bonding_curve_progress_pct=snapshot.bonding_curve_progress_pct,
                ingest_mode=snapshot.ingest_mode,
            )
            events.append(ev_init)
            st.lifecycle_events.append(ev_init)

        progress = snapshot.bonding_curve_progress_pct
        if progress is not None:
            st.latest_progress_pct = progress
            if not st.token.reached_20pct_curve and progress >= self.config.analytic_curve_20pct_threshold:
                st.token.reached_20pct_curve = True
                ev_20 = MarketLifecycleEventModel(
                    mint=mint,
                    old_state=st.token.current_market_state,
                    new_state=st.token.current_market_state,
                    slot=snapshot.slot,
                    ts_chain=snapshot.ts_chain,
                    ts_recv=snapshot.ts_recv,
                    reason="REACHED_20PCT_CURVE_MILESTONE",
                    bonding_curve_progress_pct=progress,
                    ingest_mode=snapshot.ingest_mode,
                )
                events.append(ev_20)
                st.lifecycle_events.append(ev_20)

        st.last_activity_at = snapshot.ts_recv
        if snapshot.slot is not None:
            st.last_slot = snapshot.slot

        if complete and st.token.current_market_state != MarketState.GRADUATED:
            _, _, mig_ev = self.on_migration(
                mint=mint,
                pool_address=pool_address,
                slot=snapshot.slot,
                ts_chain=snapshot.ts_chain,
                ts_recv=snapshot.ts_recv,
                migration_signature=migration_signature,
                ingest_mode=snapshot.ingest_mode,
            )
            events.append(mig_ev)

        return events

    def on_migration(
        self,
        mint: str,
        *,
        pool_address: str | None,
        quote_mint: str = WSOL_MINT,
        slot: int | None = None,
        ts_chain: datetime | None = None,
        ts_recv: datetime | None = None,
        migration_signature: str | None = None,
        market_type: MarketType = MarketType.PUMPSWAP_AMM,
        is_verified_pool: bool = True,
        ingest_mode: IngestMode = IngestMode.LIVE,
    ) -> tuple[TokenModel, MarketInstanceModel | None, MarketLifecycleEventModel]:
        """Transition `BONDING_CURVE -> GRADUATED`, close curve market, and open separate AMM market."""
        recv = ts_recv or _utc_now()
        st = self._ensure_token_record(
            mint,
            ts_recv=recv,
            ts_chain=ts_chain,
            initial_state=MarketState.BONDING_CURVE,
        )
        old_state = st.token.current_market_state

        bc_market = st.markets.get(f"bc:{mint}")
        if bc_market is not None and bc_market.status == "ACTIVE":
            bc_market.status = "MIGRATED"
            bc_market.end_slot = slot
            bc_market.end_time = ts_chain or recv

        new_market: MarketInstanceModel | None = None
        if pool_address:
            prefix = "pumpswap" if market_type == MarketType.PUMPSWAP_AMM else market_type.value.lower()
            amm_market_id = f"{prefix}:{pool_address}"
            new_market = st.markets.get(amm_market_id)
            if new_market is None:
                new_market = MarketInstanceModel(
                    market_id=amm_market_id,
                    mint=mint,
                    market_type=market_type,
                    pool_address=pool_address,
                    bonding_curve_address=bc_market.bonding_curve_address if bc_market else None,
                    base_mint=mint,
                    quote_mint=quote_mint,
                    start_slot=slot,
                    start_time=ts_chain or recv,
                    status="ACTIVE",
                    is_verified_pool=is_verified_pool,
                )
                st.markets[amm_market_id] = new_market
            st.active_market_id = amm_market_id

        st.token.current_market_state = MarketState.GRADUATED
        st.last_activity_at = recv
        if slot is not None:
            st.last_slot = slot

        ev = MarketLifecycleEventModel(
            mint=mint,
            old_state=old_state,
            new_state=MarketState.GRADUATED,
            slot=slot,
            ts_chain=ts_chain,
            ts_recv=recv,
            reason="MIGRATED_TO_AMM",
            migration_signature=migration_signature,
            bonding_curve_progress_pct=Decimal("100"),
            ingest_mode=ingest_mode,
        )
        st.lifecycle_events.append(ev)
        return st.token, new_market, ev

    def on_swap_activity(self, swap: SwapEventModel) -> list[MarketLifecycleEventModel]:
        """Record swap activity on either Bonding Curve or PumpSwap without merging markets."""
        events: list[MarketLifecycleEventModel] = []
        if swap.market_type == MarketType.PUMP_BONDING_CURVE:
            st = self._ensure_token_record(
                swap.mint,
                ts_recv=swap.ts_recv,
                ts_chain=swap.ts_chain,
                decimals=swap.token_decimals,
                initial_state=MarketState.UNKNOWN,
            )
            if st.token.current_market_state == MarketState.UNKNOWN:
                _, _, create_evs = self.on_token_created(
                    swap.mint,
                    ts_recv=swap.ts_recv,
                    ts_chain=swap.ts_chain,
                    slot=swap.slot,
                    decimals=swap.token_decimals,
                    ingest_mode=swap.ingest_mode,
                )
                events.extend(create_evs)
        else:
            st = self._ensure_token_record(
                swap.mint,
                ts_recv=swap.ts_recv,
                ts_chain=swap.ts_chain,
                decimals=swap.token_decimals,
                initial_state=MarketState.BONDING_CURVE,
            )
            if st.token.current_market_state != MarketState.GRADUATED:
                _, _, mig_ev = self.on_migration(
                    swap.mint,
                    pool_address=swap.pool_address,
                    quote_mint=swap.quote_mint,
                    slot=swap.slot,
                    ts_chain=swap.ts_chain,
                    ts_recv=swap.ts_recv,
                    migration_signature=swap.signature,
                    market_type=swap.market_type,
                    ingest_mode=swap.ingest_mode,
                )
                events.append(mig_ev)

        st.last_activity_at = max(st.last_activity_at, swap.ts_recv)
        if swap.slot is not None:
            st.last_slot = swap.slot
        return events

    def expire_inactive(
        self,
        *,
        now: datetime | None = None,
        inactivity_timeout_s: int | None = None,
    ) -> list[MarketLifecycleEventModel]:
        """Transition tokens idle for >= `inactivity_timeout_s` to `MarketState.INACTIVE`."""
        ref = now or _utc_now()
        timeout_s = (
            inactivity_timeout_s if inactivity_timeout_s is not None else self.config.inactivity_timeout_s
        )
        cutoff = ref - timedelta(seconds=timeout_s)
        events: list[MarketLifecycleEventModel] = []

        for st in self._tokens.values():
            if st.token.current_market_state == MarketState.INACTIVE:
                continue
            if st.last_activity_at <= cutoff:
                old_state = st.token.current_market_state
                st.token.current_market_state = MarketState.INACTIVE
                for market in st.markets.values():
                    if market.status == "ACTIVE":
                        market.status = "INACTIVE"
                        market.end_time = ref
                ev = MarketLifecycleEventModel(
                    mint=st.token.mint,
                    old_state=old_state,
                    new_state=MarketState.INACTIVE,
                    slot=st.last_slot,
                    ts_chain=None,
                    ts_recv=ref,
                    reason=f"INACTIVITY_TIMEOUT_{timeout_s}S",
                    bonding_curve_progress_pct=st.latest_progress_pct,
                    ingest_mode=IngestMode.LIVE,
                )
                st.lifecycle_events.append(ev)
                events.append(ev)
        return events
