"""Versioned Solana program registry, Base58 codec, and Ed25519 PDA derivation.

Empirical constants match `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py`,
`price_stream.py`, and `curve_bot.py`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from data.models import MarketType, ProgramVersionModel, VerificationStatus

PUMP_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP_PROGRAM_ID = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
METEORA_DAMM_V2_PROGRAM_ID = "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG"
METEORA_DBC_PROGRAM_ID = "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN"
RAYDIUM_CPMM_PROGRAM_ID = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"

WSOL_MINT = "So11111111111111111111111111111111111111112"
SYSTEM_SOL_MINT = "11111111111111111111111111111111"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

SOL_QUOTE_MINTS: frozenset[str] = frozenset({WSOL_MINT, SYSTEM_SOL_MINT})

# Known non-standard curve tokens (e.g. $PUMP trading on PumpSwap while curve account misleads).
VOID_NON_STANDARD_CURVE_MINTS: frozenset[str] = frozenset({"pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"})

BONDING_CURVE_FEE_BPS = 125  # 1.25% in curve_bot.py — NOT verified historically.

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX: dict[str, int] = {ch: idx for idx, ch in enumerate(_B58_ALPHABET)}

_ED25519_P = 2**255 - 19
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P


def b58decode(value: str) -> bytes:
    """Decode a Base58 string into raw bytes, preserving leading zero bytes."""
    if not value:
        return b""
    num = 0
    for ch in value:
        idx = _B58_INDEX.get(ch)
        if idx is None:
            raise ValueError(f"Invalid Base58 character {ch!r} in {value!r}")
        num = num * 58 + idx
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    leading_zeros = len(value) - len(value.lstrip("1"))
    return (b"\x00" * leading_zeros) + raw


def b58encode(data: bytes) -> str:
    """Encode raw bytes into a Base58 string, preserving leading zero bytes."""
    if not data:
        return ""
    num = int.from_bytes(data, "big")
    chars: list[str] = []
    while num:
        num, rem = divmod(num, 58)
        chars.append(_B58_ALPHABET[rem])
    leading_ones = len(data) - len(data.lstrip(b"\x00"))
    return ("1" * leading_ones) + "".join(reversed(chars))


def is_on_ed25519_curve(pubkey_bytes: bytes) -> bool:
    """Return True if 32 bytes lie on the Ed25519 curve (PDAs must be off-curve)."""
    if len(pubkey_bytes) != 32:
        raise ValueError(f"Expected 32 bytes for Ed25519 point check, got {len(pubkey_bytes)}")
    y = int.from_bytes(pubkey_bytes, "little") & ((1 << 255) - 1)
    if y >= _ED25519_P:
        return False
    u = (y * y - 1) % _ED25519_P
    v = (_ED25519_D * y * y + 1) % _ED25519_P
    x2 = (u * pow(v, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
    if x2 == 0:
        return True
    return pow(x2, (_ED25519_P - 1) // 2, _ED25519_P) == 1


def find_program_address(seeds: Sequence[bytes], program_id: str) -> tuple[str, int]:
    """Derive a Solana Program Derived Address (PDA) and its bump seed."""
    prog_bytes = b58decode(program_id)
    if len(prog_bytes) != 32:
        raise ValueError(f"Program ID must decode to 32 bytes, got {len(prog_bytes)}")
    seed_blob = b"".join(seeds)
    for bump in range(255, -1, -1):
        digest = hashlib.sha256(seed_blob + bytes([bump]) + prog_bytes + b"ProgramDerivedAddress").digest()
        if not is_on_ed25519_curve(digest):
            return b58encode(digest), bump
    raise ValueError(f"Unable to derive off-curve PDA for program {program_id}")


def derive_bonding_curve_pda(mint: str, program_id: str = PUMP_PROGRAM_ID) -> str:
    """Derive Pump.fun bonding curve PDA matching `price_stream.py:bonding_curve_address`."""
    mint_bytes = b58decode(mint)
    if len(mint_bytes) != 32:
        raise ValueError(f"Mint must decode to 32 bytes, got {len(mint_bytes)} for {mint!r}")
    pda, _ = find_program_address([b"bonding-curve", mint_bytes], program_id)
    return pda


@dataclass(frozen=True, slots=True)
class FeeScheduleSpec:
    """Explicit fee metadata preventing unverified fees from silently entering historical trades."""

    name: str
    program_id: str
    fee_bps: int
    verification_status: VerificationStatus
    allow_historical_hardcode: bool
    source_documentation: str
    notes: str


_DEFAULT_EFFECTIVE_FROM = datetime(2024, 1, 1, 0, 0, 0, tzinfo=UTC)
_DEFAULT_VERIFIED_AT = datetime(2026, 12, 4, 0, 0, 0, tzinfo=UTC)


class ProgramRegistry:
    """Versioned registry of Solana programs and fee verification metadata."""

    def __init__(self) -> None:
        self._versions: dict[str, list[ProgramVersionModel]] = {}
        self._market_types: dict[str, MarketType] = {
            PUMP_PROGRAM_ID: MarketType.PUMP_BONDING_CURVE,
            PUMPSWAP_PROGRAM_ID: MarketType.PUMPSWAP_AMM,
            METEORA_DAMM_V2_PROGRAM_ID: MarketType.METEORA_DAMM_V2,
            METEORA_DBC_PROGRAM_ID: MarketType.METEORA_DBC,
            RAYDIUM_CPMM_PROGRAM_ID: MarketType.RAYDIUM_CPMM,
        }
        self._fee_schedules: dict[str, FeeScheduleSpec] = {
            "pump_bonding_curve": FeeScheduleSpec(
                name="pump_bonding_curve",
                program_id=PUMP_PROGRAM_ID,
                fee_bps=BONDING_CURVE_FEE_BPS,
                verification_status=VerificationStatus.NOT_VERIFIED,
                allow_historical_hardcode=False,
                source_documentation="PUMPFUN_ALPHA_RESEARCH_V2_2/tools/curve_bot.py (--curve-fee-bps 125)",
                notes=(
                    "1.25% bonding curve fee is NOT verified across historical regimes; "
                    "never hardcode into historical trade reconstruction without explicit verification flag."
                ),
            )
        }

    def register(
        self,
        entry: ProgramVersionModel,
        *,
        market_type: MarketType | None = None,
    ) -> None:
        """Register a versioned program entry."""
        bucket = self._versions.setdefault(entry.program_id, [])
        bucket = [e for e in bucket if e.version != entry.version]
        bucket.append(entry)
        bucket.sort(key=lambda item: item.effective_from)
        self._versions[entry.program_id] = bucket
        if market_type is not None:
            self._market_types[entry.program_id] = market_type

    def register_fee_schedule(self, spec: FeeScheduleSpec) -> None:
        """Register a fee schedule specification."""
        self._fee_schedules[spec.name] = spec

    def get_fee_schedule(self, name: str) -> FeeScheduleSpec | None:
        """Retrieve a fee schedule spec by name."""
        return self._fee_schedules.get(name)

    def get_active_version(
        self,
        program_id: str,
        at_time: datetime | None = None,
    ) -> ProgramVersionModel | None:
        """Return the active ProgramVersionModel for `program_id` at `at_time` (or latest)."""
        entries = self._versions.get(program_id)
        if not entries:
            return None
        if at_time is None:
            return entries[-1]
        ref = at_time.astimezone(UTC) if at_time.tzinfo else at_time.replace(tzinfo=UTC)
        matches = [
            e for e in entries if e.effective_from <= ref and (e.effective_to is None or ref < e.effective_to)
        ]
        return matches[-1] if matches else None

    def list_versions(self, program_id: str | None = None) -> list[ProgramVersionModel]:
        """Return all registered versions, optionally filtered by `program_id`."""
        if program_id is not None:
            return list(self._versions.get(program_id, []))
        out: list[ProgramVersionModel] = []
        for entries in self._versions.values():
            out.extend(entries)
        return out

    def market_type_for_program(self, program_id: str) -> MarketType:
        """Return the canonical MarketType for a program ID."""
        return self._market_types.get(program_id, MarketType.EXTERNAL_UNKNOWN)

    def verification_status(
        self,
        program_id: str,
        at_time: datetime | None = None,
    ) -> VerificationStatus:
        """Return explicit VerificationStatus for `program_id`."""
        entry = self.get_active_version(program_id, at_time=at_time)
        if entry is None:
            return VerificationStatus.NOT_VERIFIED
        return entry.decoder_status

    def is_verified(self, program_id: str, at_time: datetime | None = None) -> bool:
        """Return True only when program has official IDL or empirical verification."""
        return self.verification_status(program_id, at_time=at_time) in (
            VerificationStatus.VERIFIED_OFFICIAL_IDL,
            VerificationStatus.VERIFIED_EMPIRICAL,
        )


def get_default_program_registry() -> ProgramRegistry:
    """Build the default Stage 0 ProgramRegistry with empirical and unverified entries."""
    registry = ProgramRegistry()
    registry.register(
        ProgramVersionModel(
            program_id=PUMP_PROGRAM_ID,
            version="pump-empirical-v1",
            idl_hash=hashlib.sha256(b"pump:TradeEvent:bddb7fd34ee661ee:Curve:49").hexdigest()[:32],
            effective_from=_DEFAULT_EFFECTIVE_FROM,
            effective_to=None,
            verified_at=_DEFAULT_VERIFIED_AT,
            source_documentation=(
                "PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py, tools/curve_bot.py, tools/price_stream.py"
            ),
            decoder_status=VerificationStatus.VERIFIED_EMPIRICAL,
        ),
        market_type=MarketType.PUMP_BONDING_CURVE,
    )
    registry.register(
        ProgramVersionModel(
            program_id=PUMPSWAP_PROGRAM_ID,
            version="pumpswap-empirical-v1",
            idl_hash=hashlib.sha256(
                b"pumpswap:BuyEvent:67f4521f2cf57777:SellEvent:3e2f370aa503dc2a:Pool:203"
            ).hexdigest()[:32],
            effective_from=_DEFAULT_EFFECTIVE_FROM,
            effective_to=None,
            verified_at=_DEFAULT_VERIFIED_AT,
            source_documentation=("PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py, tools/price_stream.py"),
            decoder_status=VerificationStatus.VERIFIED_EMPIRICAL,
        ),
        market_type=MarketType.PUMPSWAP_AMM,
    )
    registry.register(
        ProgramVersionModel(
            program_id=METEORA_DAMM_V2_PROGRAM_ID,
            version="meteora-damm-v2-unverified",
            idl_hash="NOT_VERIFIED",
            effective_from=_DEFAULT_EFFECTIVE_FROM,
            effective_to=None,
            verified_at=_DEFAULT_VERIFIED_AT,
            source_documentation=(
                "Section 7 & PUMPFUN_ALPHA_RESEARCH_V2_2/tools/price_stream.py "
                "(separate MarketType.METEORA_DAMM_V2; never decode swap events by guesswork)"
            ),
            decoder_status=VerificationStatus.NOT_VERIFIED,
        ),
        market_type=MarketType.METEORA_DAMM_V2,
    )
    return registry
