"""Strumien cen (tylko odczyt): adresy krzywych/pul, dekodowanie kont, lista obserwowanych, zapis tickow, uzycie w botach."""
import base64
import json
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.hold_bot import HoldBot, parser as hold_parser  # noqa: E402
from tools.price_stream import (PUMP_PROGRAM, PUMPSWAP_PROGRAM, WSOL, PriceStream, b58decode, b58encode,  # noqa: E402
                                bonding_curve_address, curve_price_sol, decode_curve, decode_pool, parser, token_amount,
                                watchlist)

SOL = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
JELLY = "As3rxG4S3zAfWiKfxdJmZNP2YERkif94yio9MZ7Jpump"


def addr(i):
    return b58encode(bytes([i]) * 32)


def curve_bytes(vt, vs, complete=False):
    return b"\0" * 8 + struct.pack("<QQQQQ", vt, vs, 0, 0, 0) + bytes([1 if complete else 0])


def pool_bytes(base_mint, base_vault, quote_vault):
    d = b"\0" * 11
    for a in (addr(9), base_mint, WSOL, addr(8), base_vault, quote_vault):
        d += b58decode(a)
    return d + b"\0" * 40


def token_bytes(amount):
    return b"\0" * 64 + struct.pack("<Q", amount) + b"\0" * 93


def test_bonding_curve_address_matches_pump_fun():
    assert bonding_curve_address(JELLY) == "GAeycX7szu9qQBEXbJCLFBTX22qvnVQRxiNEv2wkSKJY"
    assert b58encode(b58decode(WSOL)) == WSOL


def test_decoders():
    vt, vs, done = decode_curve(curve_bytes(800_000_000 * 10 ** 6, 40 * 10 ** 9))
    assert not done and abs(curve_price_sol(vt, vs) - 5e-8) < 1e-15
    p = decode_pool(pool_bytes(JELLY, addr(1), addr(2)))
    assert p["base_mint"] == JELLY and p["quote_mint"] == WSOL and p["base_vault"] == addr(1)
    assert token_amount(token_bytes(123)) == 123 and decode_curve(b"x") is None


def test_watchlist_solana_young_and_open_positions(tmp_path):
    (tmp_path / "realpaper_summary.json").write_text(json.dumps({
        "watch": [{"mint": "A", "chain": SOL, "symbol": "A", "complete": False}, {"mint": "E", "chain": "eip155:56"}],
        "strategies": [{"open": [{"mint": "B", "chain": SOL, "symbol": "B"}]}]}))
    (tmp_path / "livepart_summary.json").write_text(json.dumps({"strategies": [{"open": [{"mint": "C", "chain": SOL}]}]}))
    w = watchlist(tmp_path)
    assert set(w) == {"A", "B", "C"} and w["A"]["complete"] is False and w["B"]["why"] == "otwarta pozycja"


class FakeWS:
    def __init__(self):
        self.sent = []

    def send(self, o):
        self.sent.append(o)


def _stream(tmp_path, accounts):
    def http(url, body=None):
        if "jup.ag" in url:
            return {WSOL: {"usdPrice": 100.0}}
        if body and body["method"] == "getAccountInfo":
            owner, data = accounts[body["params"][0]]
            return {"result": {"value": {"owner": owner, "data": [base64.b64encode(data).decode(), "base64"]}}}
        return None
    s = PriceStream(tmp_path, parser().parse_args(["--dir", str(tmp_path)]), http=http)
    s.ws = FakeWS()
    s.refresh_sol()
    return s


def _notify(s, account, data, sub_id):
    req = next(r for r, a in s.pending.items() if a == account)
    s.on_message(json.dumps({"id": req, "result": sub_id}))
    s.on_message(json.dumps({"params": {"subscription": sub_id, "result": {"value": {"data": [base64.b64encode(data).decode(), "base64"]}}}}))


def test_curve_coin_ticks_and_prices_file(tmp_path):
    curve = bonding_curve_address(JELLY)
    s = _stream(tmp_path, {curve: (PUMP_PROGRAM, curve_bytes(800_000_000 * 10 ** 6, 40 * 10 ** 9))})
    (tmp_path / "realpaper_summary.json").write_text(json.dumps({"watch": [{"mint": JELLY, "chain": SOL, "symbol": "JELLY"}]}))
    s.sync_watch()
    assert s.subs[curve]["role"] == "curve" and s.ws.sent[0]["method"] == "accountSubscribe"
    _notify(s, curve, curve_bytes(800_000_000 * 10 ** 6, 40 * 10 ** 9), 7)
    s.write()
    out = json.loads((tmp_path / "stream_prices.json").read_text())
    assert abs(out["prices"][JELLY]["usd"] - 5e-6) < 1e-12 and out["prices"][JELLY]["src"] == "curve" and out["ticks"] == 1
    rows = list((tmp_path / "ticks").rglob(f"{JELLY}.csv"))[0].read_text().splitlines()
    assert rows[0].startswith("ts_ms,") and len(rows) == 2


def test_graduated_coin_uses_pool_vaults_and_unwatch(tmp_path):
    pool, bv, qv = addr(3), addr(4), addr(5)
    curve = bonding_curve_address(JELLY)
    s = _stream(tmp_path, {curve: (PUMP_PROGRAM, curve_bytes(1, 1, complete=True)), pool: (PUMPSWAP_PROGRAM, pool_bytes(JELLY, bv, qv))})
    (tmp_path / "livepart_summary.json").write_text(json.dumps({"strategies": [{"open": [{"mint": JELLY, "chain": SOL}]}]}))
    s.http_orig = s.http
    s.http = lambda url, body=None: [{"dexId": "pumpswap", "pairAddress": pool, "quoteToken": {"address": WSOL}}] if "dexscreener" in url else s.http_orig(url, body)
    s.sync_watch()
    assert {v["role"] for v in s.subs.values()} == {"base", "quote"}
    _notify(s, bv, token_bytes(50_000_000 * 10 ** 6), 11)
    assert JELLY not in s.prices or not s.prices[JELLY].get("usd")  # jedna rezerwa to za malo
    _notify(s, qv, token_bytes(400 * 10 ** 9), 12)
    assert abs(s.prices[JELLY]["usd"] - 400 / 50_000_000 * 100) < 1e-12 and s.prices[JELLY]["liq_sol"] == 400
    (tmp_path / "livepart_summary.json").write_text(json.dumps({"strategies": [{"open": []}]}))
    s.last_watch = 0
    s.sync_watch()
    assert s.subs  # sprzedana moneta - dalej sledzona do 2 h od pierwszego pojawienia (przebiegi do badan)
    s.a.follow_s = 0
    s.last_watch = 0
    s.sync_watch()
    assert not s.subs and s.ws.sent[-1]["method"] == "accountUnsubscribe" and JELLY not in s.prices


def test_bot_prefers_fresh_stream_price(tmp_path):
    (tmp_path / "radar_summary.json").write_text(json.dumps({"events": []}))
    calls = []

    def get(url):
        calls.append(url)
        return {"trades": [{"priceUsd": "1.0", "blockTimeMs": time.time() * 1000}]}
    sp = {"updated_at_ms": time.time() * 1000, "connected": True, "prices": {"S": {"usd": 2.5, "ts": time.time()}}}
    (tmp_path / "stream_prices.json").write_text(json.dumps(sp))
    plain = HoldBot(tmp_path, hold_parser().parse_args(["--dir", str(tmp_path)]), get=get)
    plain.step()
    assert plain.price(SOL, "S")[0] == 1.0  # istniejace boty (bez --use-stream) nie czytaja strumienia
    calls.clear()
    b = HoldBot(tmp_path, hold_parser().parse_args(["--dir", str(tmp_path), "--use-stream", "--api-price-every", "30"]), get=get)
    b.step()
    assert b.price(SOL, "S")[0] == 2.5 and not calls
    b.price(SOL, "X")
    b.step()
    b.price(SOL, "X")  # API najwyzej co 30 s na token
    assert len(calls) == 1
    sp["updated_at_ms"] -= 60_000  # strumien nie zyje -> API
    (tmp_path / "stream_prices.json").write_text(json.dumps(sp))
    b.step()
    assert b.price(SOL, "S")[0] == 1.0


def damm_bytes(mint_a, vault_b, sqrt_price):
    d = bytearray(1112)
    d[168:200] = b58decode(mint_a)
    d[200:232] = b58decode(WSOL)
    d[232:264] = b58decode(addr(6))
    d[264:296] = b58decode(vault_b)
    d[456:472] = sqrt_price.to_bytes(16, "little")
    return bytes(d)


def test_meteora_damm_pool_price_and_liquidity(tmp_path):
    from tools.price_stream import DAMM_PROGRAM, damm_price_sol, decode_damm
    met, pool, qv = addr(11), addr(12), addr(13)
    sqrt = int((5e-7 * 1e9 / 1e6) ** 0.5 * 2 ** 64)  # 5e-7 SOL za token (6 miejsc)
    assert abs(damm_price_sol(decode_damm(damm_bytes(met, qv, sqrt))["sqrt_price"]) - 5e-7) < 1e-12
    s = _stream(tmp_path, {bonding_curve_address(met): (None, b""), pool: (DAMM_PROGRAM, damm_bytes(met, qv, sqrt))})
    (tmp_path / "realpaper_summary.json").write_text(json.dumps({"watch": [{"mint": met, "chain": SOL, "symbol": "MET", "pool": pool}]}))
    s.sync_watch()
    assert {v["role"] for v in s.subs.values()} == {"damm", "dquote"}
    _notify(s, pool, damm_bytes(met, qv, sqrt), 21)
    _notify(s, qv, token_bytes(25 * 10 ** 9), 22)
    pr = s.prices[met]
    assert pr["src"] == "damm" and pr["liq_sol"] == 25 and abs(pr["usd"] - 5e-7 * 100) < 1e-9


def test_live_migration_event_written(tmp_path):
    curve = addr(30)
    s = _stream(tmp_path, {})
    orig = s.http

    def http(url, body=None):
        if body and body["method"] == "getSignaturesForAddress":
            return {"result": [{"signature": "SIG1"}]}
        if body and body["method"] == "getTransaction":
            return {"result": {"meta": {"preTokenBalances": [{"owner": curve, "mint": JELLY}], "postTokenBalances": []}}}
        return orig(url, body)
    s.http = http
    s.subscribe_migrations()
    assert s.ws.sent[-1]["method"] == "programSubscribe"
    s.on_message(json.dumps({"id": s.mig_req, "result": 77}))
    note = {"method": "programNotification", "params": {"subscription": 77, "result": {"value": {"pubkey": curve}}}}
    s.on_message(json.dumps(note))
    s.on_message(json.dumps(note))  # powtorka tej samej krzywej - jedno zdarzenie
    ev = json.loads((tmp_path / "migrations.json").read_text())["events"]
    assert [e["mint"] for e in ev] == [JELLY] and s.stats["migrations"] == 1
