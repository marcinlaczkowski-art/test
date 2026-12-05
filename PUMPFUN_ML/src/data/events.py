"""Dekodery zdarzen z logow programow ("Program data: <base64>") - czyste funkcje, bez sieci.

pump.fun (krzywa, program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P):
  TradeEvent  - kazda transakcja na krzywej: mint, SOL, tokeny, kupno/sprzedaz, portfel, czas, rezerwy krzywej PO transakcji
                (z rezerw: cena, kapitalizacja, postep krzywej - bez dodatkowych zapytan),
  CreateEvent - start monety: nazwa, symbol, uri metadanych (IPFS), mint, krzywa, tworca.
PumpSwap (po migracji): BuyEvent / SellEvent - jak w PUMPFUN_ALPHA_RESEARCH_V2_2/tools/chain_feed.py.
Uklad pol zgodny z chain_feed (sprawdzone na serwerze 4.12: 98/100 transakcji zgodnych z API pump.fun); pola rezerw - IDL pump.fun.
"""
import base64
import hashlib
import struct

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
TOKEN_SUPPLY_RAW = 1_000_000_000 * 10 ** 6
INIT_REAL_TOKENS_RAW = 793_100_000 * 10 ** 6


def _disc(name):
    return hashlib.sha256(f"event:{name}".encode()).digest()[:8]


EV_TRADE = bytes.fromhex("bddb7fd34ee661ee")
EV_CREATE = _disc("CreateEvent")
EV_AMM_BUY = bytes.fromhex("67f4521f2cf57777")
EV_AMM_SELL = bytes.fromhex("3e2f370aa503dc2a")

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58(b):
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


def _string(raw, off):
    n = struct.unpack_from("<I", raw, off)[0]
    if n > 512 or off + 4 + n > len(raw):
        raise ValueError("zly napis")
    return raw[off + 4: off + 4 + n].decode("utf-8", errors="replace"), off + 4 + n


def decode_trade(raw):
    """pump.fun TradeEvent -> dict albo None. sol/tok w jednostkach surowych (lamporty / 1e-6 tokena)."""
    if raw[:8] != EV_TRADE or len(raw) < 129:
        return None
    sol, tok = struct.unpack_from("<QQ", raw, 40)
    vsr, vtr, rsr, rtr = struct.unpack_from("<QQQQ", raw, 97)
    e = {"kind": "trade", "venue": "pump", "mint": b58(raw[8:40]), "is_buy": raw[56] == 1, "user": b58(raw[57:89]),
         "sol": sol, "tok": tok, "ts": struct.unpack_from("<q", raw, 89)[0], "vsr": vsr, "vtr": vtr, "rsr": rsr, "rtr": rtr,
         "creator": None}
    if len(raw) >= 209:
        e["creator"] = b58(raw[177:209])
    return e


def decode_create(raw):
    """pump.fun CreateEvent -> dict albo None (name, symbol, uri, mint, curve, user, creator, ts)."""
    if raw[:8] != EV_CREATE:
        return None
    try:
        name, o = _string(raw, 8)
        symbol, o = _string(raw, o)
        uri, o = _string(raw, o)
        if len(raw) < o + 96:
            return None
        e = {"kind": "create", "name": name, "symbol": symbol, "uri": uri, "mint": b58(raw[o:o + 32]),
             "curve": b58(raw[o + 32:o + 64]), "user": b58(raw[o + 64:o + 96]), "creator": None, "ts": None}
        if len(raw) >= o + 136:
            e["creator"] = b58(raw[o + 96:o + 128])
            e["ts"] = struct.unpack_from("<q", raw, o + 128)[0]
        return e
    except (ValueError, struct.error):
        return None


def decode_amm(raw):
    """PumpSwap BuyEvent / SellEvent -> dict albo None (bez minta - jest tylko pula)."""
    head = raw[:8]
    if head not in (EV_AMM_BUY, EV_AMM_SELL) or len(raw) < 184:
        return None
    ts, base = struct.unpack_from("<qQ", raw, 8)
    q = struct.unpack_from("<Q", raw, 112)[0]
    return {"kind": "amm", "venue": "pump_amm", "is_buy": head == EV_AMM_BUY, "ts": ts, "tok": base, "sol": q,
            "pool": b58(raw[120:152]), "user": b58(raw[152:184])}


DECODERS = (decode_trade, decode_create, decode_amm)


def events_from_logs(logs):
    """Lista linii logu transakcji -> lista zdarzen (w kolejnosci wystapienia)."""
    out = []
    for line in logs or ():
        if not line.startswith("Program data: "):
            continue
        try:
            raw = base64.b64decode(line[14:])
        except (ValueError, TypeError):
            continue
        for dec in DECODERS:
            e = dec(raw)
            if e:
                out.append(e)
                break
    return out


def curve_price_sol(vsr, vtr):
    """Cena tokena w SOL z rezerw wirtualnych (lamporty, surowe tokeny 6 miejsc)."""
    return (vsr / 1e9) / (vtr / 1e6) if vtr else 0.0


def curve_mc_sol(vsr, vtr):
    return curve_price_sol(vsr, vtr) * TOKEN_SUPPLY_RAW / 1e6


def curve_progress(rtr):
    return max(0.0, min(1.0, 1.0 - rtr / INIT_REAL_TOKENS_RAW))
