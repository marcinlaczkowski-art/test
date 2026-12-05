"""Canonical Pydantic v2 domain models for ALPHA SCALPER V2.1 Stage 0.

Strict rules enforced here:
1. All datetimes MUST be timezone-aware UTC (`tzinfo == timezone.utc`).
2. Unknown timestamps MUST remain `None` (never substituted from another timestamp).
3. `BACKFILL` events MUST NOT carry synthetic `availability_ts`.
4. Financial raw token/lamport amounts MUST be exact Python `int` (`>= 0`), never float.
5. `BondingCurve` and `PumpSwap` markets carry distinct `market_type` and `market_id`.
6. Both `trader` (on-chain signer/user) and `trader_api` (API relayer/trader) are preserved.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Validate that a datetime is timezone-aware UTC without inventing missing values."""
    if dt is None:
        return None
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"Naive datetime is forbidden by TIMESTAMP_POLICY: {dt!r}")
    return dt.astimezone(UTC)


class MarketState(StrEnum):
    """Required Section 7 MarketState lifecycle enum."""

    UNKNOWN = "UNKNOWN"
    BONDING_CURVE = "BONDING_CURVE"
    GRADUATED = "GRADUATED"
    INACTIVE = "INACTIVE"


class MarketType(StrEnum):
    """Distinct market venues — never merge Bonding Curve and PumpSwap series."""

    PUMP_BONDING_CURVE = "PUMP_BONDING_CURVE"
    PUMP_NON_STANDARD_CURVE = "PUMP_NON_STANDARD_CURVE"
    PUMPSWAP_AMM = "PUMPSWAP_AMM"
    METEORA_DAMM_V2 = "METEORA_DAMM_V2"
    METEORA_DBC = "METEORA_DBC"
    RAYDIUM_CPMM = "RAYDIUM_CPMM"
    RAYDIUM_LAUNCHPAD = "RAYDIUM_LAUNCHPAD"
    EXTERNAL_UNKNOWN = "EXTERNAL_UNKNOWN"


class IngestMode(StrEnum):
    LIVE = "LIVE"
    BACKFILL = "BACKFILL"
    MOCK = "MOCK"


class CommitmentLevel(StrEnum):
    PROCESSED = "processed"
    CONFIRMED = "confirmed"
    FINALIZED = "finalized"


class DataQualityFlag(StrEnum):
    CLEAN = "CLEAN"
    BACKFILL_API_PUMPFUN = "BACKFILL_API_PUMPFUN"
    BACKFILL_PRICE_STREAM = "BACKFILL_PRICE_STREAM"
    LOG_TRUNCATED = "LOG_TRUNCATED"
    GAP_DETECTED = "GAP_DETECTED"
    GAP_RECOVERED = "GAP_RECOVERED"
    GAP_PARTIAL = "GAP_PARTIAL"
    NON_STANDARD_CURVE = "NON_STANDARD_CURVE"
    NON_WSOL_QUOTE = "NON_WSOL_QUOTE"
    UNVERIFIED_POOL = "UNVERIFIED_POOL"
    FOREIGN_POOL_IGNORED = "FOREIGN_POOL_IGNORED"
    UNKNOWN_INSTRUCTION = "UNKNOWN_INSTRUCTION"
    SLOT_REORGED = "SLOT_REORGED"
    MOCK_SYNTHETIC = "MOCK_SYNTHETIC"
    INCOMPLETE = "INCOMPLETE"


class DedupConfidence(StrEnum):
    EXACT_4TUPLE = "EXACT_4TUPLE"
    SIGNATURE_EVENT_INDEX = "SIGNATURE_EVENT_INDEX"
    API_ORDINAL_SURROGATE = "API_ORDINAL_SURROGATE"
    PAYLOAD_HASH_SURROGATE = "PAYLOAD_HASH_SURROGATE"


class VerificationStatus(StrEnum):
    VERIFIED_OFFICIAL_IDL = "VERIFIED_OFFICIAL_IDL"
    VERIFIED_EMPIRICAL = "VERIFIED_EMPIRICAL"
    NOT_VERIFIED = "NOT_VERIFIED"


class SwapSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class TimestampEnvelope(BaseModel):
    """Complete Section 8 timestamp and provenance chain for every event."""

    model_config = ConfigDict(frozen=False, extra="forbid")

    slot: int | None = Field(default=None, ge=0)
    tx_index: int | None = Field(default=None, ge=0)
    instruction_index: int | None = Field(default=None, ge=0)
    inner_instruction_index: int | None = Field(default=None, ge=0)
    event_index: int | None = Field(default=None, ge=0)

    ts_chain: datetime | None = None
    ts_published: datetime | None = None
    ts_recv: datetime
    ts_indicator: datetime | None = None
    ts_signal: datetime | None = None

    # Stage 0 execution timestamps MUST remain None (reserved for future stages)
    ts_exec_submit: datetime | None = None
    ts_exec_landed: datetime | None = None
    ts_exec_finalized: datetime | None = None

    process_monotonic_ns: int = Field(ge=0)
    collector_instance_id: str = Field(min_length=1)
    boot_id: str = Field(min_length=1)

    ingest_mode: IngestMode
    commitment: CommitmentLevel = CommitmentLevel.CONFIRMED
    data_quality: DataQualityFlag = DataQualityFlag.CLEAN
    availability_ts: datetime | None = None
    ts_chain_source: str | None = None

    @field_validator(
        "ts_chain",
        "ts_published",
        "ts_recv",
        "ts_indicator",
        "ts_signal",
        "ts_exec_submit",
        "ts_exec_landed",
        "ts_exec_finalized",
        "availability_ts",
    )
    @classmethod
    def _validate_utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)

    @model_validator(mode="after")
    def _enforce_timestamp_policy(self) -> TimestampEnvelope:
        if (
            self.ts_exec_submit is not None
            or self.ts_exec_landed is not None
            or self.ts_exec_finalized is not None
        ):
            raise ValueError("Stage 0 forbids populating ts_exec_* fields.")
        if self.ingest_mode == IngestMode.BACKFILL and self.availability_ts is not None:
            raise ValueError(
                "Section 3.1 / 6.5 / 8 violation: BACKFILL events must have availability_ts=None "
                "(never assign synthetic historical availability)."
            )
        if self.ingest_mode == IngestMode.LIVE and self.availability_ts is None:
            self.availability_ts = self.ts_recv
        return self


class CanonicalEventKey(BaseModel):
    """Section 10 & 11.2 deduplication key with explicit confidence when indices are missing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_key: str
    signature: str
    instruction_index: int | None = None
    inner_instruction_index: int | None = None
    event_index: int | None = None
    first_seen_at: datetime
    first_provider: str
    dedup_confidence: DedupConfidence

    @field_validator("first_seen_at")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        res = ensure_utc(v)
        assert res is not None
        return res

    @classmethod
    def build(
        cls,
        *,
        signature: str,
        instruction_index: int | None,
        inner_instruction_index: int | None,
        event_index: int | None,
        first_seen_at: datetime,
        first_provider: str,
        surrogate_hint: str | None = None,
    ) -> CanonicalEventKey:
        if (
            instruction_index is not None
            and inner_instruction_index is not None
            and event_index is not None
        ):
            raw_key = f"{signature}:{instruction_index}:{inner_instruction_index}:{event_index}"
            conf = DedupConfidence.EXACT_4TUPLE
        elif event_index is not None:
            ix_part = str(instruction_index) if instruction_index is not None else "na"
            in_part = str(inner_instruction_index) if inner_instruction_index is not None else "na"
            raw_key = f"{signature}:{ix_part}:{in_part}:{event_index}"
            conf = DedupConfidence.SIGNATURE_EVENT_INDEX
        elif surrogate_hint:
            digest = hashlib.sha256(f"{signature}|{surrogate_hint}".encode()).hexdigest()[:20]
            raw_key = f"{signature}:surrogate:{digest}"
            conf = DedupConfidence.API_ORDINAL_SURROGATE
        else:
            digest = hashlib.sha256(signature.encode()).hexdigest()[:20]
            raw_key = f"{signature}:hash:{digest}"
            conf = DedupConfidence.PAYLOAD_HASH_SURROGATE
        return cls(
            event_key=raw_key,
            signature=signature,
            instruction_index=instruction_index,
            inner_instruction_index=inner_instruction_index,
            event_index=event_index,
            first_seen_at=first_seen_at,
            first_provider=first_provider,
            dedup_confidence=conf,
        )


class RawEventModel(BaseModel):
    """Section 11.1 `raw_events` row — preserves every message from every provider."""

    model_config = ConfigDict(extra="forbid")

    id: str
    provider: str
    provider_message_id: str | None = None
    event_type: str
    payload: dict[str, Any]
    payload_hash: str
    ts_recv: datetime
    ts_published: datetime | None = None
    slot: int | None = Field(default=None, ge=0)
    signature: str | None = None
    commitment: CommitmentLevel = CommitmentLevel.CONFIRMED
    ingest_mode: IngestMode
    collector_instance_id: str
    decoder_version: str
    created_at: datetime

    @field_validator("ts_recv", "ts_published", "created_at")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)


class ChainEventModel(BaseModel):
    """Section 11.2 `chain_events` canonical blockchain event."""

    model_config = ConfigDict(extra="forbid")

    event_key: str
    signature: str
    slot: int | None = Field(default=None, ge=0)
    tx_index: int | None = Field(default=None, ge=0)
    instruction_index: int | None = Field(default=None, ge=0)
    inner_instruction_index: int | None = Field(default=None, ge=0)
    event_index: int | None = Field(default=None, ge=0)
    program_id: str
    event_type: str
    ts_chain: datetime | None = None
    ts_recv: datetime
    commitment: CommitmentLevel = CommitmentLevel.CONFIRMED
    ingest_mode: IngestMode
    data_quality: DataQualityFlag = DataQualityFlag.CLEAN
    availability_ts: datetime | None = None
    process_monotonic_ns: int = Field(default=0, ge=0)
    collector_instance_id: str = "alpha-collector-01"
    boot_id: str = "boot-0"
    raw_payload_reference: str

    @field_validator("ts_chain", "ts_recv", "availability_ts")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)

    @model_validator(mode="after")
    def _check_backfill_availability(self) -> ChainEventModel:
        if self.ingest_mode == IngestMode.BACKFILL and self.availability_ts is not None:
            raise ValueError("BACKFILL ChainEventModel cannot set availability_ts.")
        return self


class TokenModel(BaseModel):
    """Section 11.3 `tokens` table model."""

    model_config = ConfigDict(extra="forbid")

    mint: str
    creator: str | None = None
    name: str | None = None
    symbol: str | None = None
    decimals: int = Field(default=6, ge=0, le=18)
    token_program: str | None = None
    creation_signature: str | None = None
    created_at_chain: datetime | None = None
    first_seen_recv: datetime
    metadata_uri: str | None = None
    token_version: str = "SPL_OR_TOKEN2022"
    current_market_state: MarketState = MarketState.UNKNOWN
    reached_20pct_curve: bool = False
    is_non_standard_curve: bool = False

    @field_validator("created_at_chain", "first_seen_recv")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)


class MarketInstanceModel(BaseModel):
    """Section 11.4 `market_instances` — strictly separates Bonding Curve vs PumpSwap."""

    model_config = ConfigDict(extra="forbid")

    market_id: str
    mint: str
    market_type: MarketType
    pool_address: str | None = None
    bonding_curve_address: str | None = None
    base_mint: str
    quote_mint: str
    start_slot: int | None = Field(default=None, ge=0)
    end_slot: int | None = Field(default=None, ge=0)
    start_time: datetime
    end_time: datetime | None = None
    status: str = "ACTIVE"
    program_version: str = "v1"
    is_verified_pool: bool = True

    @field_validator("start_time", "end_time")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)


class MarketLifecycleEventModel(BaseModel):
    """Section 11.4 `market_lifecycle_events` state transition record."""

    model_config = ConfigDict(extra="forbid")

    mint: str
    old_state: MarketState
    new_state: MarketState
    slot: int | None = Field(default=None, ge=0)
    ts_chain: datetime | None = None
    ts_recv: datetime
    reason: str
    migration_signature: str | None = None
    bonding_curve_progress_pct: Decimal | None = None
    ingest_mode: IngestMode = IngestMode.LIVE

    @field_validator("ts_chain", "ts_recv")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)


class SwapEventModel(BaseModel):
    """Section 11.5 `swap_events` with exact integer raw amounts and dual trader fields."""

    model_config = ConfigDict(extra="forbid")

    signature: str
    event_key: str
    mint: str
    market_id: str
    market_type: MarketType
    pool_address: str
    program_id: str
    instruction_type: str
    side: SwapSide
    quote_mint: str
    quote_decimals: int = Field(default=9, ge=0, le=18)
    token_decimals: int = Field(default=6, ge=0, le=18)
    quote_amount_raw: int = Field(ge=0)
    quote_amount_ui: Decimal
    token_amount_raw: int = Field(ge=0)
    token_amount_ui: Decimal
    sol_equivalent_ui: Decimal | None = None
    price: Decimal
    price_in_sol: Decimal | None = None
    trader: str | None = None
    trader_api: str | None = None
    lp_fee_bps: int | None = None
    protocol_fee_bps: int | None = None
    ts_chain: datetime | None = None
    ts_recv: datetime
    availability_ts: datetime | None = None
    slot: int | None = Field(default=None, ge=0)
    decoder_version: str
    commitment: CommitmentLevel = CommitmentLevel.CONFIRMED
    ingest_mode: IngestMode
    data_quality: DataQualityFlag = DataQualityFlag.CLEAN

    @field_validator("quote_amount_raw", "token_amount_raw", mode="before")
    @classmethod
    def _reject_float_raw(cls, v: Any) -> int:
        if isinstance(v, float) or isinstance(v, bool):
            raise ValueError(f"Raw financial amount must be exact integer, got {type(v).__name__}")
        return int(v)

    @field_validator("ts_chain", "ts_recv", "availability_ts")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)

    @model_validator(mode="after")
    def _check_backfill(self) -> SwapEventModel:
        if self.ingest_mode == IngestMode.BACKFILL and self.availability_ts is not None:
            raise ValueError("BACKFILL SwapEventModel cannot carry synthetic availability_ts.")
        return self


class ReserveSnapshotModel(BaseModel):
    """Section 11.6 `reserve_snapshots` per-transaction / account-update reserve state."""

    model_config = ConfigDict(extra="forbid")

    market_id: str
    market_type: MarketType
    mint: str
    pool_address: str
    slot: int | None = Field(default=None, ge=0)
    ts_chain: datetime | None = None
    ts_recv: datetime
    quote_mint: str
    real_sol_reserves: int | None = Field(default=None, ge=0)
    virtual_sol_reserves: int | None = Field(default=None, ge=0)
    token_reserves: int = Field(ge=0)
    virtual_token_reserves: int | None = Field(default=None, ge=0)
    supply_raw: int | None = Field(default=None, ge=0)
    bonding_curve_progress_pct: Decimal | None = None
    is_non_standard_curve: bool = False
    snapshot_type: str
    reconstruction_status: str
    decoder_version: str
    ingest_mode: IngestMode = IngestMode.LIVE

    @field_validator("ts_chain", "ts_recv")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)


class CollectorSessionModel(BaseModel):
    """Section 11.7 `collector_sessions` checkpoint & telemetry row."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    provider: str
    started_at: datetime
    ended_at: datetime | None = None
    last_slot: int | None = Field(default=None, ge=0)
    last_signature: str | None = None
    last_event_ts: datetime | None = None
    status: str = "RUNNING"
    received_events: int = 0
    persisted_events: int = 0
    recovered_events: int = 0
    dropped_events: int = 0

    @field_validator("started_at", "ended_at", "last_event_ts")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)


class CoverageGapModel(BaseModel):
    """Section 11.7 `coverage_gaps` record."""

    model_config = ConfigDict(extra="forbid")

    gap_id: str
    provider: str
    start_slot: int | None = Field(default=None, ge=0)
    end_slot: int | None = Field(default=None, ge=0)
    detected_at: datetime
    recovery_status: Literal["GAP_DETECTED", "RECOVERED", "PARTIAL", "UNRECOVERABLE"]
    recovered_at: datetime | None = None
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator("detected_at", "recovered_at")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)


class DataQualityEventModel(BaseModel):
    """Section 11.7 `data_quality_events` record."""

    model_config = ConfigDict(extra="forbid")

    event_type: str
    severity: Literal["INFO", "WARN", "ERROR", "CRITICAL"]
    provider: str
    mint: str | None = None
    slot: int | None = Field(default=None, ge=0)
    ts_recv: datetime
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator("ts_recv")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        res = ensure_utc(v)
        assert res is not None
        return res


class ProgramVersionModel(BaseModel):
    """Section 11.7 `program_versions` versioned registry entry."""

    model_config = ConfigDict(extra="forbid")

    program_id: str
    version: str
    idl_hash: str
    effective_from: datetime
    effective_to: datetime | None = None
    verified_at: datetime
    source_documentation: str
    decoder_status: VerificationStatus

    @field_validator("effective_from", "effective_to", "verified_at")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v)
