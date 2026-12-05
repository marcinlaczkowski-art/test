"""Low-level Anchor `"Program data:"` and Solana program log decoder.

Empirical offsets verified against `PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py`.
Unknown discriminators and unrecognized instructions are NEVER silently dropped:
they emit `instruction_type="UNKNOWN_INSTRUCTION"` with
`data_quality=DataQualityFlag.UNKNOWN_INSTRUCTION` and full raw payload preserved.
"""

from __future__ import annotations

import base64
import binascii
import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from data.idl_registry import (
    KNOWN_BENIGN_INSTRUCTION_NAMES,
    PUMP_TRADE_EVENT_DISC,
    PUMPSWAP_BUY_EVENT_DISC,
    PUMPSWAP_SELL_EVENT_DISC,
    IdlRegistry,
    get_default_idl_registry,
)
from data.models import DataQualityFlag, SwapSide
from data.program_registry import (
    PUMP_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
    b58encode,
)

_RE_INVOKE = re.compile(r"^Program ([1-9A-HJ-NP-Za-km-z]{32,44}) invoke \[(\d+)\]$")
_RE_DONE = re.compile(r"^Program ([1-9A-HJ-NP-Za-km-z]{32,44}) (?:success|failed.*)$")
_RE_INSTRUCTION = re.compile(r"^Program log:\s*Instruction:\s*(.+?)\s*$")
_PROGRAM_DATA_PREFIX = "Program data: "


def _timestamp_from_epoch_s(timestamp_s: int) -> datetime | None:
    """Convert Unix epoch seconds to UTC datetime without falling back to ts_recv."""
    if timestamp_s <= 0:
        return None
    try:
        return datetime.fromtimestamp(timestamp_s, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class DecodedAnchorEvent:
    """Decoded instruction or Anchor event extracted from Solana logs."""

    program_id: str
    instruction_type: str
    venue: str
    discriminator_hex: str | None
    mint: str | None = None
    pool: str | None = None
    side: SwapSide | None = None
    user: str | None = None
    token_amount_raw: int | None = None
    quote_amount_raw: int | None = None
    pool_base_token_reserves: int | None = None
    pool_quote_token_reserves: int | None = None
    lp_fee_bps: int | None = None
    protocol_fee_bps: int | None = None
    timestamp_s: int | None = None
    ts_chain: datetime | None = None
    ts_chain_source: str | None = None
    data_quality: DataQualityFlag = DataQualityFlag.CLEAN
    raw_payload_b64: str | None = None
    raw_bytes_len: int = 0
    instruction_index: int | None = None
    inner_instruction_index: int | None = None
    event_index: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LogDecodeResult:
    """Complete result of scanning a Solana transaction's `logMessages`."""

    events: list[DecodedAnchorEvent]
    log_truncated: bool
    invoked_programs: tuple[str, ...]
    unknown_count: int
    create_detected: bool


class InstructionDecoder:
    """Decodes Pump.fun & PumpSwap Anchor events and instruction logs."""

    def __init__(self, idl_registry: IdlRegistry | None = None) -> None:
        self._idl = idl_registry or get_default_idl_registry()

    def decode_program_data(
        self,
        b64_payload: str,
        *,
        event_index: int = 0,
        program_id: str | None = None,
        instruction_index: int | None = None,
        inner_instruction_index: int | None = None,
    ) -> DecodedAnchorEvent:
        """Decode one base64 `"Program data: "` buffer; preserve unknown discriminators."""
        cleaned = b64_payload.strip()
        try:
            buf = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError) as exc:
            return DecodedAnchorEvent(
                program_id=program_id or "UNKNOWN_PROGRAM",
                instruction_type="UNKNOWN_INSTRUCTION",
                venue="unknown",
                discriminator_hex=None,
                data_quality=DataQualityFlag.UNKNOWN_INSTRUCTION,
                raw_payload_b64=cleaned,
                raw_bytes_len=0,
                instruction_index=instruction_index,
                inner_instruction_index=inner_instruction_index,
                event_index=event_index,
                extra={"decode_error": f"invalid_base64: {exc}"},
            )

        disc = buf[:8] if len(buf) >= 8 else buf
        disc_hex = disc.hex() if disc else None

        # Only decode empirically verified schemas; unverified programs stay UNKNOWN_INSTRUCTION.
        if disc == PUMP_TRADE_EVENT_DISC and len(buf) >= 97:
            mint = b58encode(buf[8:40])
            sol_amount, token_amount = struct.unpack_from("<QQ", buf, 40)
            is_buy = bool(buf[56])
            user = b58encode(buf[57:89])
            timestamp_s = struct.unpack_from("<q", buf, 89)[0]
            ts_chain = _timestamp_from_epoch_s(timestamp_s)
            return DecodedAnchorEvent(
                program_id=PUMP_PROGRAM_ID,
                instruction_type="PUMP_TRADE",
                venue="pump",
                discriminator_hex=disc_hex,
                mint=mint,
                pool=None,
                side=SwapSide.BUY if is_buy else SwapSide.SELL,
                user=user,
                token_amount_raw=int(token_amount),
                quote_amount_raw=int(sol_amount),
                timestamp_s=int(timestamp_s),
                ts_chain=ts_chain,
                ts_chain_source="anchor_event_timestamp" if ts_chain is not None else None,
                data_quality=DataQualityFlag.CLEAN,
                raw_payload_b64=cleaned,
                raw_bytes_len=len(buf),
                instruction_index=instruction_index,
                inner_instruction_index=inner_instruction_index,
                event_index=event_index,
            )

        if disc in (PUMPSWAP_BUY_EVENT_DISC, PUMPSWAP_SELL_EVENT_DISC) and len(buf) >= 184:
            is_buy = disc == PUMPSWAP_BUY_EVENT_DISC
            timestamp_s = struct.unpack_from("<q", buf, 8)[0]
            base_amount = struct.unpack_from("<Q", buf, 16)[0]
            pool_base_token_reserves = struct.unpack_from("<Q", buf, 48)[0]
            pool_quote_token_reserves = struct.unpack_from("<Q", buf, 56)[0]
            lp_fee_bps = struct.unpack_from("<Q", buf, 72)[0]
            protocol_fee_bps = struct.unpack_from("<Q", buf, 88)[0]
            user_quote_amount = struct.unpack_from("<Q", buf, 112)[0]
            pool = b58encode(buf[120:152])
            user = b58encode(buf[152:184])
            ts_chain = _timestamp_from_epoch_s(timestamp_s)
            return DecodedAnchorEvent(
                program_id=PUMPSWAP_PROGRAM_ID,
                instruction_type="PUMPSWAP_BUY" if is_buy else "PUMPSWAP_SELL",
                venue="pump_amm",
                discriminator_hex=disc_hex,
                mint=None,
                pool=pool,
                side=SwapSide.BUY if is_buy else SwapSide.SELL,
                user=user,
                token_amount_raw=int(base_amount),
                quote_amount_raw=int(user_quote_amount),
                pool_base_token_reserves=int(pool_base_token_reserves),
                pool_quote_token_reserves=int(pool_quote_token_reserves),
                lp_fee_bps=int(lp_fee_bps),
                protocol_fee_bps=int(protocol_fee_bps),
                timestamp_s=int(timestamp_s),
                ts_chain=ts_chain,
                ts_chain_source="anchor_event_timestamp" if ts_chain is not None else None,
                data_quality=DataQualityFlag.CLEAN,
                raw_payload_b64=cleaned,
                raw_bytes_len=len(buf),
                instruction_index=instruction_index,
                inner_instruction_index=inner_instruction_index,
                event_index=event_index,
            )

        spec = self._idl.lookup_by_discriminator(disc) if len(disc) == 8 else None
        reason = (
            f"truncated_buffer_for_{spec.name}: expected>={spec.min_length} got={len(buf)}"
            if spec is not None
            else "unrecognized_discriminator"
        )
        return DecodedAnchorEvent(
            program_id=program_id or (spec.program_id if spec else "UNKNOWN_PROGRAM"),
            instruction_type="UNKNOWN_INSTRUCTION",
            venue="unknown",
            discriminator_hex=disc_hex,
            data_quality=DataQualityFlag.UNKNOWN_INSTRUCTION,
            raw_payload_b64=cleaned,
            raw_bytes_len=len(buf),
            instruction_index=instruction_index,
            inner_instruction_index=inner_instruction_index,
            event_index=event_index,
            extra={"reason": reason, "matched_spec": spec.name if spec else None},
        )

    def decode_logs(self, logs: Sequence[str] | None) -> LogDecodeResult:
        """Scan Solana `logMessages` sequentially, preserving instruction/event indices."""
        if not logs:
            return LogDecodeResult(
                events=[],
                log_truncated=False,
                invoked_programs=(),
                unknown_count=0,
                create_detected=False,
            )

        events: list[DecodedAnchorEvent] = []
        stack: list[str] = []
        invoked_seen: list[str] = []
        log_truncated = False
        create_detected = False
        unknown_count = 0
        event_idx = 0
        top_ix_idx = -1
        inner_ix_idx = 0

        for raw_line in logs:
            line = raw_line.rstrip("\r\n")
            if "Log truncated" in line:
                log_truncated = True
                continue

            m_inv = _RE_INVOKE.match(line)
            if m_inv:
                pid = m_inv.group(1)
                depth = int(m_inv.group(2))
                if depth == 1:
                    top_ix_idx += 1
                    inner_ix_idx = 0
                else:
                    inner_ix_idx += 1
                stack.append(pid)
                if pid not in invoked_seen:
                    invoked_seen.append(pid)
                continue

            m_done = _RE_DONE.match(line)
            if m_done:
                pid = m_done.group(1)
                if stack and stack[-1] == pid:
                    stack.pop()
                elif pid in stack:
                    idx = len(stack) - 1 - stack[::-1].index(pid)
                    del stack[idx:]
                continue

            current_program = stack[-1] if stack else None
            ix_idx = top_ix_idx if top_ix_idx >= 0 else None
            in_idx = inner_ix_idx if len(stack) > 1 else 0 if ix_idx is not None else None

            m_instr = _RE_INSTRUCTION.match(line)
            if m_instr:
                instr_name = m_instr.group(1).strip()
                if instr_name in ("Create", "CreateV2") and (
                    current_program is None or current_program == PUMP_PROGRAM_ID
                ):
                    create_detected = True
                    events.append(
                        DecodedAnchorEvent(
                            program_id=PUMP_PROGRAM_ID,
                            instruction_type="PUMP_CREATE_V2" if instr_name == "CreateV2" else "PUMP_CREATE",
                            venue="pump",
                            discriminator_hex=None,
                            data_quality=DataQualityFlag.CLEAN,
                            raw_payload_b64=None,
                            raw_bytes_len=0,
                            instruction_index=ix_idx,
                            inner_instruction_index=in_idx,
                            event_index=event_idx,
                            extra={"instruction_log": instr_name},
                        )
                    )
                    event_idx += 1
                elif (
                    current_program in (PUMP_PROGRAM_ID, PUMPSWAP_PROGRAM_ID)
                    and instr_name not in KNOWN_BENIGN_INSTRUCTION_NAMES
                ):
                    unknown_count += 1
                    events.append(
                        DecodedAnchorEvent(
                            program_id=current_program,
                            instruction_type="UNKNOWN_INSTRUCTION",
                            venue="unknown",
                            discriminator_hex=None,
                            data_quality=DataQualityFlag.UNKNOWN_INSTRUCTION,
                            raw_payload_b64=None,
                            raw_bytes_len=0,
                            instruction_index=ix_idx,
                            inner_instruction_index=in_idx,
                            event_index=event_idx,
                            extra={"instruction_log": instr_name, "raw_log_line": line},
                        )
                    )
                    event_idx += 1
                continue

            if line.startswith(_PROGRAM_DATA_PREFIX):
                b64_part = line[len(_PROGRAM_DATA_PREFIX) :]
                decoded = self.decode_program_data(
                    b64_part,
                    event_index=event_idx,
                    program_id=current_program,
                    instruction_index=ix_idx,
                    inner_instruction_index=in_idx,
                )
                if decoded.instruction_type == "UNKNOWN_INSTRUCTION":
                    unknown_count += 1
                events.append(decoded)
                event_idx += 1

        return LogDecodeResult(
            events=events,
            log_truncated=log_truncated,
            invoked_programs=tuple(invoked_seen),
            unknown_count=unknown_count,
            create_detected=create_detected,
        )
