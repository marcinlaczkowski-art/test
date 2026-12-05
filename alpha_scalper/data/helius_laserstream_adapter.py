"""Helius LaserStream gRPC adapter (Business/Pro Mainnet gated + deterministic MOCK mode).

Official Helius LaserStream gRPC on Solana Mainnet requires a Business ($499/mo)
or Professional ($999/mo) plan. Without confirmed credentials and plan access,
the live gRPC stream is explicitly marked `NOT_VERIFIED` / `BLOCKED`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import grpc

from config.settings import HeliusConfig, mask_sensitive_text
from data.idl_registry import (
    DECODER_VERSION,
    PUMP_TRADE_EVENT_DISC,
    PUMPSWAP_BUY_EVENT_DISC,
    PUMPSWAP_SELL_EVENT_DISC,
)
from data.models import (
    CommitmentLevel,
    DataQualityFlag,
    IngestMode,
    RawEventModel,
    VerificationStatus,
)
from data.program_registry import (
    PUMP_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
    b58decode,
    b58encode,
)


def _deterministic_pubkey(seed_text: str) -> str:
    digest = hashlib.sha256(seed_text.encode("utf-8")).digest()
    return b58encode(digest)


def _build_mock_pump_trade_b64(
    *,
    mint: str,
    sol_amount: int,
    token_amount: int,
    is_buy: bool,
    user: str,
    timestamp_s: int,
) -> str:
    buf = bytearray(97)
    buf[0:8] = PUMP_TRADE_EVENT_DISC
    buf[8:40] = b58decode(mint)
    struct.pack_into("<QQ", buf, 40, sol_amount, token_amount)
    buf[56] = 1 if is_buy else 0
    buf[57:89] = b58decode(user)
    struct.pack_into("<q", buf, 89, timestamp_s)
    return base64.b64encode(bytes(buf)).decode("ascii")


def _build_mock_pumpswap_b64(
    *,
    is_buy: bool,
    timestamp_s: int,
    base_amount: int,
    pool_base_reserves: int,
    pool_quote_reserves: int,
    lp_fee_bps: int,
    protocol_fee_bps: int,
    user_quote_amount: int,
    pool: str,
    user: str,
) -> str:
    buf = bytearray(184)
    buf[0:8] = PUMPSWAP_BUY_EVENT_DISC if is_buy else PUMPSWAP_SELL_EVENT_DISC
    struct.pack_into("<qQ", buf, 8, timestamp_s, base_amount)
    struct.pack_into("<QQ", buf, 48, pool_base_reserves, pool_quote_reserves)
    struct.pack_into("<Q", buf, 72, lp_fee_bps)
    struct.pack_into("<Q", buf, 88, protocol_fee_bps)
    struct.pack_into("<Q", buf, 112, user_quote_amount)
    buf[120:152] = b58decode(pool)
    buf[152:184] = b58decode(user)
    return base64.b64encode(bytes(buf)).decode("ascii")


class HeliusLaserStreamAdapter:
    """Adapter for Helius LaserStream gRPC with explicit plan/verification gating and MOCK mode."""

    PROVIDER_NAME = "helius_laserstream"
    PLAN_REQUIREMENT = "Helius Business ($499/mo) or Professional ($999/mo) plan on Mainnet"

    def __init__(
        self,
        config: HeliusConfig | None = None,
        *,
        mock_mode: bool = True,
        plan_confirmed: bool = False,
        collector_instance_id: str = "alpha-collector-01",
        commitment: CommitmentLevel = CommitmentLevel.CONFIRMED,
        mock_seed: int = 42,
    ) -> None:
        self.config = config or HeliusConfig()
        self.mock_mode = mock_mode
        self.plan_confirmed = plan_confirmed
        self.collector_instance_id = collector_instance_id
        self.commitment = commitment
        self.mock_seed = mock_seed
        self._channel: grpc.aio.Channel | None = None
        self._connected = False

    def provider_status(self) -> dict[str, Any]:
        """Return explicit verification & plan status without exposing tokens."""
        has_creds = bool(self.config.laserstream_endpoint.strip()) and self.config.laserstream_token_len > 0
        if self.mock_mode:
            status = VerificationStatus.NOT_VERIFIED
            state = "MOCK_SYNTHETIC_ONLY"
        elif has_creds and self.plan_confirmed:
            status = VerificationStatus.VERIFIED_EMPIRICAL
            state = "READY_GRPC"
        else:
            status = VerificationStatus.NOT_VERIFIED
            state = "BLOCKED_PLAN_OR_CREDENTIALS_MISSING"
        return {
            "provider": self.PROVIDER_NAME,
            "state": state,
            "verification_status": status.value,
            "plan_requirement": self.PLAN_REQUIREMENT,
            "endpoint_configured": bool(self.config.laserstream_endpoint.strip()),
            "token_len": self.config.laserstream_token_len,
            "plan_confirmed": self.plan_confirmed,
            "mock_mode": self.mock_mode,
            "live_coverage_claimed": False if self.mock_mode else (has_creds and self.plan_confirmed),
        }

    async def connect(self) -> None:
        """Open gRPC channel in live mode (gated on credentials & plan) or ready MOCK mode."""
        if self.mock_mode:
            self._connected = True
            return

        endpoint = self.config.laserstream_endpoint.strip()
        token = self.config.laserstream_token.get_secret_value().strip()
        if not endpoint or not token or not self.plan_confirmed:
            raise PermissionError(
                f"Helius LaserStream live mode BLOCKED ({VerificationStatus.NOT_VERIFIED.value}): "
                f"requires {self.PLAN_REQUIREMENT}, configured endpoint, and non-empty token. "
                f"Endpoint={mask_sensitive_text(endpoint) or '<unset>'}, token_len={len(token)}, "
                f"plan_confirmed={self.plan_confirmed}."
            )

        target = endpoint.replace("https://", "").replace("http://", "")
        if target.startswith("grpcs://") or endpoint.startswith("https://"):
            target = target.replace("grpcs://", "")
            self._channel = grpc.aio.secure_channel(target, grpc.ssl_channel_credentials())
        else:
            self._channel = grpc.aio.insecure_channel(target)
        self._connected = True

    async def close(self) -> None:
        """Close open gRPC channel cleanly."""
        self._connected = False
        if self._channel is not None:
            await self._channel.close()
            self._channel = None

    async def stream_events(self, *, max_events: int | None = None) -> AsyncIterator[RawEventModel]:
        """Yield `RawEventModel` items (deterministic synthetic events in MOCK mode)."""
        if not self._connected:
            await self.connect()

        if not self.mock_mode:
            raise NotImplementedError(
                "Live Helius LaserStream protobuf stub execution requires generated Yellowstone/LaserStream "
                "gRPC stubs and confirmed Business/Pro endpoint access."
            )

        base_dt = datetime(2026, 12, 5, 0, 0, 0, tzinfo=UTC)
        mint = _deterministic_pubkey(f"mock-mint-{self.mock_seed}")
        pool = _deterministic_pubkey(f"mock-pool-{self.mock_seed}")
        user = _deterministic_pubkey(f"mock-user-{self.mock_seed}")
        total = max_events if max_events is not None else 6

        for idx in range(total):
            ev_dt = base_dt + timedelta(seconds=idx * 2)
            slot = 310_000_000 + idx
            sig = b58encode(hashlib.sha256(f"mock-sig-{self.mock_seed}-{idx}".encode()).digest() * 2)[:88]
            ts_s = int(ev_dt.timestamp())

            if idx == 0:
                logs = [
                    f"Program {PUMP_PROGRAM_ID} invoke [1]",
                    "Program log: Instruction: Create",
                    f"Program data: {_build_mock_pump_trade_b64(mint=mint, sol_amount=1_000_000_000, token_amount=34_000_000_000_000, is_buy=True, user=user, timestamp_s=ts_s)}",
                    f"Program {PUMP_PROGRAM_ID} success",
                ]
                ev_type = "mock_pump_create_trade"
            elif idx < max(2, total - 2):
                logs = [
                    f"Program {PUMP_PROGRAM_ID} invoke [1]",
                    "Program log: Instruction: Buy",
                    f"Program data: {_build_mock_pump_trade_b64(mint=mint, sol_amount=2_000_000_000, token_amount=50_000_000_000_000, is_buy=True, user=user, timestamp_s=ts_s)}",
                    f"Program {PUMP_PROGRAM_ID} success",
                ]
                ev_type = "mock_pump_trade"
            else:
                is_buy = (idx % 2) == 0
                logs = [
                    f"Program {PUMPSWAP_PROGRAM_ID} invoke [1]",
                    f"Program log: Instruction: {'Buy' if is_buy else 'Sell'}",
                    f"Program data: {_build_mock_pumpswap_b64(is_buy=is_buy, timestamp_s=ts_s, base_amount=10_000_000_000, pool_base_reserves=200_000_000_000_000, pool_quote_reserves=85_000_000_000, lp_fee_bps=20, protocol_fee_bps=5, user_quote_amount=500_000_000, pool=pool, user=user)}",
                    f"Program {PUMPSWAP_PROGRAM_ID} success",
                ]
                ev_type = "mock_pumpswap_trade"

            payload: dict[str, Any] = {
                "synthetic": True,
                "mock_quality": DataQualityFlag.MOCK_SYNTHETIC.value,
                "signature": sig,
                "slot": slot,
                "blockTime": ts_s,
                "logs": logs,
                "err": None,
                "mock_mint": mint,
                "mock_pool": pool,
            }
            payload_bytes = json.dumps(payload, sort_keys=True).encode("utf-8")
            payload_hash = hashlib.sha256(payload_bytes).hexdigest()

            yield RawEventModel(
                id=f"mock-ls-{self.mock_seed}-{idx}",
                provider=self.PROVIDER_NAME,
                provider_message_id=f"{slot}:{idx}",
                event_type=ev_type,
                payload=payload,
                payload_hash=payload_hash,
                ts_recv=ev_dt,
                ts_published=None,
                slot=slot,
                signature=sig,
                commitment=self.commitment,
                ingest_mode=IngestMode.MOCK,
                collector_instance_id=self.collector_instance_id,
                decoder_version=DECODER_VERSION,
                created_at=ev_dt,
            )
