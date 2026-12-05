import base64
import os
import struct

from src.data.events import EV_CREATE, EV_TRADE, INIT_REAL_TOKENS_RAW, b58


def key():
    return os.urandom(32)


def trade_raw(mint, user, is_buy, sol, tok, ts, vsr, vtr, rtr, creator=None):
    raw = EV_TRADE + mint + struct.pack("<QQ", sol, tok) + bytes([1 if is_buy else 0]) + user + struct.pack("<q", ts)
    raw += struct.pack("<QQQQ", vsr, vtr, max(0, vsr - 30 * 10 ** 9), rtr)
    raw += b"\0" * 32 + struct.pack("<QQ", 95, 0) + (creator or b"\0" * 32) + struct.pack("<QQ", 5, 0)
    return raw


def create_raw(name, symbol, uri, mint, curve, user, creator, ts):
    s = b""
    for x in (name, symbol, uri):
        b = x.encode()
        s += struct.pack("<I", len(b)) + b
    return EV_CREATE + s + mint + curve + user + creator + struct.pack("<q", ts) + struct.pack("<QQQQ", 1, 2, 3, 4)


def log_line(raw):
    return "Program data: " + base64.b64encode(raw).decode()


def curve_after(sol_in_total):
    """Rezerwy krzywej po wplacie sol_in_total lamportow (stala k jak pump.fun)."""
    vs0, vt0 = 30 * 10 ** 9, 1_073_000_000 * 10 ** 6
    vs = vs0 + sol_in_total
    vt = vs0 * vt0 // vs
    rt = INIT_REAL_TOKENS_RAW - (vt0 - vt)
    return vs, vt, rt


__all__ = ["key", "trade_raw", "create_raw", "log_line", "curve_after", "b58"]
