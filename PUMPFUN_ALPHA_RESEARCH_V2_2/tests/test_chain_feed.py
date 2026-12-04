"""Transakcje z wezla (logsSubscribe): odczyt zdarzen pump.fun / PumpSwap, format jak API pump.fun, kontrola zgodnosci."""
import base64
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.chain_feed import CHAIN, EV_BUY, EV_PUMP, EV_SELL, Feed, decode_event  # noqa: E402
from tools.price_stream import b58decode  # noqa: E402

MINT = "J6cbSsTsEaygc544a7r9sC5Hekvy6F3wDNw7UHGPpump"
USER = "J7kx5cjfc3PxP3osExyEBJYn5YAMce5tctSLtbavnAHZ"
POOL = "HPYseCb4fFzxMHRybHYjiE7KjLmJwZCA2BnzCAEGW4eQ"


def pump_ev(buy=True, sol=2_000_000_000, tok=5_000_000_000, ts=1796400000):
    return EV_PUMP + b58decode(MINT) + struct.pack("<QQ", sol, tok) + bytes([1 if buy else 0]) + b58decode(USER) + struct.pack("<q", ts) + bytes(64)


def amm_ev(buy=True, sol=1_500_000_000, tok=3_000_000_000, ts=1796400100, pool=POOL):
    b = bytearray((EV_BUY if buy else EV_SELL) + bytes(176 + 40))
    struct.pack_into("<qQ", b, 8, ts, tok)
    struct.pack_into("<Q", b, 112, sol)
    b[120:152] = b58decode(pool)
    b[152:184] = b58decode(USER)
    return bytes(b)


def log(raw):
    return "Program data: " + base64.b64encode(raw).decode()


def test_decode_events():
    e = decode_event(pump_ev(buy=False))
    assert e["venue"] == "pump" and e["mint"] == MINT and e["side"] == "sell" and e["user"] == USER and e["lamports"] == 2_000_000_000
    a = decode_event(amm_ev())
    assert a["venue"] == "pump_amm" and a["side"] == "buy" and a["pool"] == POOL and a["tok_raw"] == 3_000_000_000 and a["ts"] == 1796400100
    assert decode_event(b"\x00" * 200) is None


def test_feed_serves_chain_trades_and_checks_api():
    seed_rows = [{"txId": "OLD", "eventIndex": 5, "blockTimeMs": 1796399000000, "side": "buy", "venue": "pump",
                  "trader": {"address": "X"}, "valueNative": "1.0", "valueUsd": "70", "baseAmount": {"raw": "1", "decimals": 6}}]
    calls = []

    def http(url, timeout=15):
        calls.append(url)
        return {"trades": list(seed_rows)}
    clock = [1796400200.0]
    f = Feed("wss://x", "http://pfproxy:8095", clock=lambda: clock[0], http=http)
    r = f.request(MINT)
    assert "_nofeed=1" in calls[0] and [t["txId"] for t in r["trades"]] == ["OLD"] and f.sol_usd == 70
    f.handle(json.dumps({"jsonrpc": "2.0", "id": f"sub:{MINT}", "result": 77}))
    note = lambda sig, raws: json.dumps({"method": "logsNotification", "params": {"subscription": 77, "result": {"value": {  # noqa: E731
        "signature": sig, "err": None, "logs": ["Program log: x", *[log(x) for x in raws]]}}}})
    f.handle(note("S1", [pump_ev()]))
    f.handle(note("S2", [amm_ev(), amm_ev(buy=False, pool="So11111111111111111111111111111111111111112")]))  # obca pula pominieta
    r = f.request(MINT)
    t = r["trades"][0]
    assert [x["txId"] for x in r["trades"]] == ["S2", "S1", "OLD"] and t["venue"] == "pump_amm" and t["pool"]["address"] == POOL
    assert t["valueNative"] == "1.500000000" and float(t["valueUsd"]) == 105.0 and t["trader"]["address"] == USER
    assert f.st["unknown_pool"] == 1
    # kontrola: API widzi S1 inaczej (inny portfel) - zgodnosc liczona przy ponownym pobraniu historii
    seed_rows.append({"txId": "S1", "eventIndex": 9, "side": "buy", "trader": {"address": "INNY"}, "valueNative": "2.0", "blockTimeMs": 0})
    seed_rows.append({"txId": "S2", "eventIndex": 3, "side": "buy", "trader": {"address": USER}, "valueNative": "1.5", "blockTimeMs": 0})
    clock[0] += 1000
    f.request(MINT)
    assert f.st["match_n"] == 2 and f.st["match_ok"] == 1 and list(f.recent) == [1, 1] and f.trusted()  # portfel nie liczy sie do zaufania
    f.recent.extend([0] * 20 + [1] * 80)
    assert not f.trusted()


def test_watch_expiry_and_unsubscribe():
    clock = [1000.0]
    f = Feed("wss://x", "http://p", idle_s=60, clock=lambda: clock[0], http=lambda u, timeout=15: {"trades": []})
    f.request(MINT)
    f.handle(json.dumps({"id": f"sub:{MINT}", "result": 5}))
    f.ops.clear()
    clock[0] += 120
    f.expire()
    assert MINT not in f.watch and ("unsub", 5) in f.ops
    f.ensure("M2", until=clock[0] + 900)  # migracja - obserwowana mimo braku pytan
    clock[0] += 300
    f.expire()
    assert "M2" in f.watch


def test_non_sol_quote_pool_converted():
    q_mint = "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh"
    seed = [{"txId": "A", "eventIndex": 1, "blockTimeMs": 1, "side": "buy", "venue": "pump_amm", "pool": {"address": POOL},
             "trader": {"address": "X"}, "valueNative": "2.24", "valueUsd": "150", "quote": {"id": q_mint, "decimals": 6},
             "quoteAmount": {"raw": "100000000", "decimals": 6}, "baseAmount": {"raw": "1", "decimals": 6}}]
    f = Feed("wss://x", "http://p", clock=lambda: 1796400200.0, http=lambda u, timeout=15: {"trades": seed})
    f.request(MINT)
    f.handle(json.dumps({"id": f"sub:{MINT}", "result": 7}))
    f.handle(json.dumps({"params": {"subscription": 7, "result": {"value": {"signature": "S", "err": None,
                                                                           "logs": [log(amm_ev(sol=4_384_111))]}}}}))  # 4,384111 jednostki
    t = next(x for x in f.request(MINT)["trades"] if x["txId"] == "S")
    assert abs(float(t["valueNative"]) - 4.384111 * 0.0224) < 1e-6 and t["quote"]["id"] == q_mint and t["quoteAmount"]["raw"] == "4384111"


def test_coin_on_foreign_venue_not_served_from_chain():
    seed = [{"txId": "M", "eventIndex": 1, "blockTimeMs": 1, "side": "buy", "venue": "meteora_damm_v2", "pool": {"address": "MET"},
             "trader": {"address": "X"}, "valueNative": "1.0", "valueUsd": "70", "baseAmount": {"raw": "1", "decimals": 6}}]
    calls = []
    f = Feed("wss://x", "http://p", clock=lambda: 1796400200.0, http=lambda u, timeout=15: calls.append(u) or {"trades": seed})
    assert f.request(MINT) is None and f.st["foreign"] == 1 and MINT not in f.watch  # bez obserwacji - bez obcych zdarzen PumpSwap z tras
    assert f.request(MINT) is None and len(calls) == 1  # przez godzine bez ponownego pobierania historii
