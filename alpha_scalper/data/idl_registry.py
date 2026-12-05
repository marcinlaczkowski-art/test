"""Versioned Anchor IDL & binary layout registry for Pump.fun and PumpSwap."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from data.models import VerificationStatus
from data.program_registry import (
    METEORA_DAMM_V2_PROGRAM_ID,
    PUMP_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
)

DECODER_VERSION = "2.1.0-stage0"

# Anchor 8-byte event discriminators (verified empirically in chain_feed.py)
PUMP_TRADE_EVENT_DISC = bytes.fromhex("bddb7fd34ee661ee")
PUMPSWAP_BUY_EVENT_DISC = bytes.fromhex("67f4521f2cf57777")
PUMPSWAP_SELL_EVENT_DISC = bytes.fromhex("3e2f370aa503dc2a")

# Account byte-length minimums (verified in price_stream.py & curve_bot.py)
PUMP_BONDING_CURVE_SIZE = 206
PUMP_BONDING_CURVE_MIN_LEN = 49
PUMPSWAP_POOL_MIN_LEN = 203
METEORA_DAMM_V2_POOL_MIN_LEN = 472

# Known Pump.fun / PumpSwap instruction log markers
PUMP_CREATE_INSTRUCTION_LOG = "Instruction: Create"
PUMP_CREATE_V2_INSTRUCTION_LOG = "Instruction: CreateV2"
KNOWN_BENIGN_INSTRUCTION_NAMES: frozenset[str] = frozenset(
    {
        "Buy",
        "Sell",
        "BuyExactQuoteIn",
        "Create",
        "CreateV2",
        "CreatePool",
        "CreateConfig",
        "Deposit",
        "Withdraw",
        "Initialize",
        "Migrate",
        "SetParams",
        "ExtendAccount",
    }
)


@dataclass(frozen=True, slots=True)
class IdlEventSpec:
    """Binary specification of an Anchor event or account layout."""

    name: str
    program_id: str
    discriminator: bytes
    min_length: int
    field_offsets: tuple[tuple[str, int, str], ...]
    verification_status: VerificationStatus
    source_documentation: str

    @property
    def discriminator_hex(self) -> str:
        return self.discriminator.hex()

    @property
    def idl_hash(self) -> str:
        raw = f"{self.program_id}:{self.name}:{self.discriminator_hex}:{self.min_length}".encode()
        return hashlib.sha256(raw).hexdigest()[:32]


class IdlRegistry:
    """Lookup registry for Anchor event discriminators and account layouts."""

    def __init__(self) -> None:
        self._by_disc: dict[bytes, IdlEventSpec] = {}
        self._by_name: dict[str, IdlEventSpec] = {}

    def register_event(self, spec: IdlEventSpec) -> None:
        """Register an Anchor event binary layout spec."""
        self._by_disc[spec.discriminator] = spec
        self._by_name[spec.name] = spec

    def lookup_by_discriminator(self, discriminator: bytes) -> IdlEventSpec | None:
        """Find event spec matching an 8-byte Anchor discriminator."""
        return self._by_disc.get(discriminator)

    def get_by_name(self, name: str) -> IdlEventSpec | None:
        """Find event spec by canonical name."""
        return self._by_name.get(name)

    def all_specs(self) -> list[IdlEventSpec]:
        """Return all registered event specs."""
        return list(self._by_name.values())

    @staticmethod
    def is_supported_program(program_id: str) -> bool:
        """Return True for verified Pump.fun / PumpSwap programs."""
        return program_id in (PUMP_PROGRAM_ID, PUMPSWAP_PROGRAM_ID)

    @staticmethod
    def is_unverified_program(program_id: str) -> bool:
        """Return True for known but unverified external programs like Meteora DAMM v2."""
        return program_id == METEORA_DAMM_V2_PROGRAM_ID


def get_default_idl_registry() -> IdlRegistry:
    """Return the default Stage 0 IdlRegistry with empirically verified schemas."""
    registry = IdlRegistry()
    registry.register_event(
        IdlEventSpec(
            name="PUMP_TRADE",
            program_id=PUMP_PROGRAM_ID,
            discriminator=PUMP_TRADE_EVENT_DISC,
            min_length=97,
            field_offsets=(
                ("mint", 8, "pubkey32"),
                ("sol_amount", 40, "<Q"),
                ("token_amount", 48, "<Q"),
                ("is_buy", 56, "u8"),
                ("user", 57, "pubkey32"),
                ("timestamp_s", 89, "<q"),
            ),
            verification_status=VerificationStatus.VERIFIED_EMPIRICAL,
            source_documentation="PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py:decode_event",
        )
    )
    registry.register_event(
        IdlEventSpec(
            name="PUMPSWAP_BUY",
            program_id=PUMPSWAP_PROGRAM_ID,
            discriminator=PUMPSWAP_BUY_EVENT_DISC,
            min_length=184,
            field_offsets=(
                ("timestamp_s", 8, "<q"),
                ("base_amount", 16, "<Q"),
                ("pool_base_token_reserves", 48, "<Q"),
                ("pool_quote_token_reserves", 56, "<Q"),
                ("lp_fee_bps", 72, "<Q"),
                ("protocol_fee_bps", 88, "<Q"),
                ("user_quote_amount", 112, "<Q"),
                ("pool", 120, "pubkey32"),
                ("user", 152, "pubkey32"),
            ),
            verification_status=VerificationStatus.VERIFIED_EMPIRICAL,
            source_documentation="PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py:decode_event",
        )
    )
    registry.register_event(
        IdlEventSpec(
            name="PUMPSWAP_SELL",
            program_id=PUMPSWAP_PROGRAM_ID,
            discriminator=PUMPSWAP_SELL_EVENT_DISC,
            min_length=184,
            field_offsets=(
                ("timestamp_s", 8, "<q"),
                ("base_amount", 16, "<Q"),
                ("pool_base_token_reserves", 48, "<Q"),
                ("pool_quote_token_reserves", 56, "<Q"),
                ("lp_fee_bps", 72, "<Q"),
                ("protocol_fee_bps", 88, "<Q"),
                ("user_quote_amount", 112, "<Q"),
                ("pool", 120, "pubkey32"),
                ("user", 152, "pubkey32"),
            ),
            verification_status=VerificationStatus.VERIFIED_EMPIRICAL,
            source_documentation="PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py:decode_event",
        )
    )
    return registry
