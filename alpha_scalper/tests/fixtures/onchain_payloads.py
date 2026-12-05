"""Binary builders for verified empirical Pump.fun & PumpSwap accounts and Anchor log events."""

from __future__ import annotations

import base64
import struct

_B58_ALPHABET = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58decode_32(addr: str) -> bytes:
    """Decode a Base58 Solana public key into 32 raw bytes."""
    num = 0
    for ch in addr.encode("ascii"):
        num = num * 58 + _B58_ALPHABET.index(ch)
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = 0
    for ch in addr.encode("ascii"):
        if ch == _B58_ALPHABET[0]:
            pad += 1
        else:
            break
    out = b"\x00" * pad + raw
    if len(out) != 32:
        raise ValueError(f"Expected 32-byte pubkey for {addr}, got {len(out)} bytes")
    return out


def build_pump_trade_event_b64(
    *,
    mint: str,
    sol_amount: int,
    token_amount: int,
    is_buy: bool,
    user: str,
    timestamp_s: int,
) -> str:
    """Encode Pump.fun Anchor TradeEvent (`bddb7fd34ee661ee`, 97+ bytes) as base64."""
    disc = bytes.fromhex("bddb7fd34ee661ee")
    body = (
        disc
        + b58decode_32(mint)
        + struct.pack("<QQB", sol_amount, token_amount, 1 if is_buy else 0)
        + b58decode_32(user)
        + struct.pack("<q", timestamp_s)
    )
    return base64.b64encode(body).decode("ascii")


def build_pumpswap_event_b64(
    *,
    is_buy: bool,
    timestamp_s: int,
    base_amount: int,
    user_quote_amount: int,
    pool: str,
    user: str,
    pool_base_reserves: int = 200_000_000_000_000,
    pool_quote_reserves: int = 85_000_000_000,
    lp_fee_bps: int = 20,
    protocol_fee_bps: int = 5,
) -> str:
    """Encode PumpSwap BuyEvent (`67f4521f2cf57777`) or SellEvent (`3e2f370aa503dc2a`, >=184 B)."""
    disc = bytes.fromhex("67f4521f2cf57777" if is_buy else "3e2f370aa503dc2a")
    buf = bytearray(184)
    buf[0:8] = disc
    struct.pack_into("<q", buf, 8, timestamp_s)
    struct.pack_into("<Q", buf, 16, base_amount)
    struct.pack_into("<Q", buf, 48, pool_base_reserves)
    struct.pack_into("<Q", buf, 56, pool_quote_reserves)
    struct.pack_into("<Q", buf, 72, lp_fee_bps)
    struct.pack_into("<Q", buf, 88, protocol_fee_bps)
    struct.pack_into("<Q", buf, 112, user_quote_amount)
    buf[120:152] = b58decode_32(pool)
    buf[152:184] = b58decode_32(user)
    return base64.b64encode(bytes(buf)).decode("ascii")


def build_bonding_curve_account(
    *,
    virtual_token_reserves: int,
    virtual_sol_reserves: int,
    real_token_reserves: int,
    real_sol_reserves: int,
    token_total_supply: int = 1_000_000_000_000_000,
    complete: bool = False,
) -> bytes:
    """Build a 206-byte Pump.fun BondingCurve account buffer matching `curve_bot.py`."""
    buf = bytearray(206)
    buf[0:8] = bytes.fromhex("17b7f83760d8ac60")
    struct.pack_into(
        "<QQQQQ",
        buf,
        8,
        virtual_token_reserves,
        virtual_sol_reserves,
        real_token_reserves,
        real_sol_reserves,
        token_total_supply,
    )
    buf[48] = 1 if complete else 0
    return bytes(buf)


def build_pumpswap_pool_account(
    *,
    creator: str,
    base_mint: str,
    quote_mint: str,
    lp_mint: str,
    base_vault: str,
    quote_vault: str,
) -> bytes:
    """Build a 211-byte PumpSwap Pool account buffer matching `price_stream.py:decode_pool`."""
    buf = bytearray(211)
    buf[0:8] = bytes.fromhex("f19a6d0411b16dbc")
    buf[11:43] = b58decode_32(creator)
    buf[43:75] = b58decode_32(base_mint)
    buf[75:107] = b58decode_32(quote_mint)
    buf[107:139] = b58decode_32(lp_mint)
    buf[139:171] = b58decode_32(base_vault)
    buf[171:203] = b58decode_32(quote_vault)
    return bytes(buf)
