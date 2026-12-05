"""forensics_monitor: create, bundel w slocie create, rozsylanie tokenow, fundator, punktacja, wybicie martwego tokena."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.forensics_monitor import (PUMP_PROGRAM, analyze_early, first_funder, is_revival,  # noqa: E402
                                     parse_create, score_launch)

MINT, CREATOR, CURVE = "MINTxpump", "CREATOR", "CURVE"


def _tx(signer, slot, deltas=(), logs=("Instruction: Buy",), transfers=(), balances=None):
    """deltas: [(owner, zmiana tokena)]; transfers: [(src, dst, sol)]; balances: (pre, post) SOL podpisujacego."""
    pre = [{"mint": MINT, "owner": o, "uiTokenAmount": {"uiAmount": max(-v, 0.0)}} for o, v in deltas]
    post = [{"mint": MINT, "owner": o, "uiTokenAmount": {"uiAmount": max(v, 0.0)}} for o, v in deltas]
    ins = [{"parsed": {"type": "transfer", "info": {"source": s, "destination": d, "lamports": int(sol * 1e9)}}}
           for s, d, sol in transfers]
    pb, qb = balances or ([0, 0], [0, 0])
    return {"slot": slot, "blockTime": 1000 + slot,
            "meta": {"err": None, "logMessages": [f"Program {PUMP_PROGRAM} invoke [1]", *logs],
                     "preTokenBalances": pre, "postTokenBalances": post, "preBalances": pb, "postBalances": qb,
                     "innerInstructions": []},
            "transaction": {"message": {"accountKeys": [{"pubkey": signer}, {"pubkey": "X"}], "instructions": ins}}}


def test_parse_create():
    tx = _tx(CREATOR, 100, [(CURVE, 0.9653e9), (CREATOR, 0.0347e9)], logs=("Instruction: Create",))
    L = parse_create(tx)
    assert L["mint"] == MINT and L["creator"] == CREATOR and L["curve"] == CURVE and L["slot"] == 100
    assert abs(L["dev_pct"] - 3.47) < 0.01
    assert parse_create(_tx(CREATOR, 100, [(CURVE, 1e6)])) is None  # zwykly zakup to nie create
    assert "name" not in L  # brak CreateEvent w logach -> bez nazwy


def test_parse_create_reads_name_symbol_uri_from_create_event():
    import base64
    import struct

    from tools.forensics_monitor import EV_CREATE

    def s(x):
        b = x.encode()
        return struct.pack("<I", len(b)) + b
    raw = EV_CREATE + s("Dogwif Ąę") + s("WIF") + s("https://ipfs.io/x") + bytes(96)
    tx = _tx(CREATOR, 100, [(CURVE, 0.9e9), (CREATOR, 0.1e9)],
             logs=("Instruction: Create", "Program data: " + base64.b64encode(raw).decode()))
    L = parse_create(tx)
    assert (L["name"], L["symbol"], L["uri"]) == ("Dogwif Ąę", "WIF", "https://ipfs.io/x")


def test_bundle_and_dispersal_like_si():
    """Przypadek SI: 3 tx w slocie create kupuja ~40% (jedna podpisana przez 6 portfeli), slot +1 rozsylanie na nowe adresy."""
    L = {"mint": MINT, "creator": CREATOR, "slot": 100, "curve": CURVE}
    txs = [
        _tx("W1", 100, [("W1", 0.0464e9), ("W2", 0.0382e9), ("W3", 0.0488e9), ("W4", 0.0649e9), ("W5", 0.0403e9),
                        ("W6", 0.0287e9), (CURVE, -0.2673e9)]),
        _tx("W7", 100, [("W7", 0.0612e9), ("W8", 0.027e9), (CURVE, -0.0882e9)]),
        _tx("W9", 100, [("W9", 0.044e9), (CURVE, -0.044e9)]),
        # slot +1: W1 rozsyla 4.64% na 6 nowych adresow (bez Buy/Sell)
        _tx("W1", 101, [("W1", -0.0464e9)] + [(f"R{i}", 0.0464e9 / 6) for i in range(6)], logs=("Instruction: Transfer",)),
        # slot +1: zwykly zakup kogos z zewnatrz - nie liczy sie do bundla ani rozsylania
        _tx("Z", 101, [("Z", 0.001e9), (CURVE, -0.001e9)]),
    ]
    e = analyze_early(L, txs)
    assert e["bundle_n"] == 9 and abs(e["bundle_pct"] - 39.95) < 0.01
    assert e["co_signed_tx"] == 2
    assert e["dispersal_from_n"] == 1 and e["dispersal_recipients_n"] == 6 and abs(e["dispersed_pct"] - 4.64) < 0.01
    pts, why = score_launch(e, {"funded_by_creator": 0, "shared_funder_n": 0, "fresh_n": 9})
    assert pts == 5 + 1 + 4 + 1 and len(why) == 4


def test_clean_launch_scores_zero():
    L = {"mint": MINT, "creator": CREATOR, "slot": 100, "curve": CURVE}
    e = analyze_early(L, [_tx("A", 104, [("A", 0.01e9), (CURVE, -0.01e9)])])
    assert e["bundle_pct"] == 0 and score_launch(e, None) == (0, [])


def test_first_funder_skips_dust_and_self():
    dust = _tx("SPAM", 1, transfers=[("SPAM", "NEW", 0.001)], balances=([0, 0], [0, 1_000_000]))
    dust["transaction"]["message"]["accountKeys"] = [{"pubkey": "SPAM"}, {"pubkey": "NEW"}]
    fund = _tx("HUB", 2, transfers=[("HUB", "NEW", 1.473)], balances=([0, 0], [0, 1_473_000_000]))
    fund["transaction"]["message"]["accountKeys"] = [{"pubkey": "HUB"}, {"pubkey": "NEW"}]
    f = first_funder([], [dust, fund], "NEW")
    assert f["funder"] == "HUB" and f["sol"] == 1.473


def test_funding_points():
    e = {"bundle_pct": 15.2, "co_signed_tx": 1, "dispersal_recipients_n": 0, "dispersed_pct": 0}
    pts, why = score_launch(e, {"funded_by_creator": 4, "shared_funder_n": 0, "fresh_n": 0})
    assert pts == 3 + 1 + 3 and any("tworca" in w for w in why)


def test_revival_rule_like_winston():
    dead = [3, 0, 1, 0, 0, 2, 0, 1]
    assert is_revival(80, 11500, dead, 12, 300, 200)
    assert not is_revival(2, 11500, dead, 12, 300, 200)            # mloda pula - zwykly start, nie wybicie
    assert not is_revival(80, 120, dead, 12, 300, 200)             # za maly wzrost
    assert not is_revival(80, 11500, [5000, 4000, 6000], 12, 300, 200)  # token nie byl martwy


# ---------------------------------------------------------------- wybicia: wiek tokena, odwrocone pary, nowa pula
import time  # noqa: E402
import types  # noqa: E402

from tools.forensics_monitor import Forensics, subject_token, token_age_h  # noqa: E402

GREEN = "G4wWqsmXAaadNr1WaQrbjCxhnfmix8ngFTTHg6NEak7E"
STONK = "6GmAFSYs4gk3FDao5FzzySQpPZaWsa4rUJHacpMpUNgx"
WSOL = "So11111111111111111111111111111111111111112"


def _pool(addr, name, base, quote, dex, created, h1=0.0, vol_h1=0.0):
    return {"attributes": {"address": addr, "name": name, "pool_created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created)),
                           "price_change_percentage": {"h1": str(h1)}, "volume_usd": {"h1": str(vol_h1)}, "fdv_usd": "130000"},
            "relationships": {"base_token": {"data": {"id": f"solana_{base}"}}, "quote_token": {"data": {"id": f"solana_{quote}"}},
                              "dex": {"data": {"id": dex}}}}


def test_subject_token_orientation():
    now = time.time()
    assert subject_token(_pool("P1", "WIN / SOL", "WINmint", WSOL, "pumpswap", now)) == ("WINmint", "WIN", False)
    # zielone kolko: GeckoTerminal opisuje nowa pule Raydium jako "STONK / zielony" - badany token jest po stronie quote
    assert subject_token(_pool("P2", "STONK / X", STONK, GREEN, "raydium", now))[0] == STONK  # STONK nie jest 'major'
    assert subject_token(_pool("P3", "SOL / X", WSOL, GREEN, "raydium", now)) == (GREEN, "X", True)
    assert subject_token(_pool("P4", "SOL / USDC", WSOL, "USDCmint", "orca", now)) == (None, None, None)


def test_token_age_is_oldest_pool():
    now = time.time()
    pools = [_pool("NEW", "X / STONK", GREEN, STONK, "raydium", now - 120), _pool("OLD", "X / STONK", GREEN, STONK, "stonkfun", now - 27 * 3600)]
    assert abs(token_age_h(pools, now) - 27) < 0.01
    assert token_age_h([], now) is None


class _Alerts:
    def __init__(self):
        self.sent, self.recent = [], []

    def send(self, kind, text, **kw):
        self.sent.append((kind, text, kw))


def _forensics(tmp_path, responses):
    a = types.SimpleNamespace(window=20, alert_score=6, fund_check_pct=10, dead_hours=12, revival_pct=300, dead_vol_usd=200,
                              revival_interval=180, new_pool_interval=60, max_queue=10, interval=3)
    f = Forensics(tmp_path, None, _Alerts(), a)
    f.gecko_paced = lambda path: next((v for k, v in responses.items() if path.startswith(k)), None)
    return f


def test_new_pool_of_old_dead_token_like_green(tmp_path):
    """Zielone kolko: 2 min po wybiciu powstaje pula Raydium dla tokena, ktory od 27 h mial prawie zerowy obrot."""
    now = time.time()
    new = _pool("RAY", "X / STONK", GREEN, STONK, "raydium", now - 60, vol_h1=30000)
    launch = _pool("CURVE", "Y / SOL", "Ypump", WSOL, "pump-fun", now - 30)  # zwykly nowy coin - pomijany
    hourly = [[now - 3600 * i, 0, 0, 0, 0, v] for i, v in enumerate([42000, 30, 2, 0, 1, 0, 3, 0, 2, 1])]
    f = _forensics(tmp_path, {
        "/networks/solana/new_pools?page=1": {"data": [new, launch]},
        "/networks/solana/new_pools?page=2": {"data": []},
        f"/networks/solana/tokens/{GREEN}/pools": {"data": [new, _pool("OLD", "X / STONK", GREEN, STONK, "stonkfun", now - 27 * 3600)]},
        "/networks/solana/pools/OLD/ohlcv": {"data": {"attributes": {"ohlcv_list": hourly}}},
    })
    f.check_new_pools()
    assert len(f.st["revivals"]) == 1
    r = f.st["revivals"][0]
    assert r["kind"] == "NOWA PULA STAREGO TOKENA" and r["mint"] == GREEN and r["dead_median_vol"] <= 200 and r["age_h"] >= 26
    assert f.alerts.sent and f.alerts.sent[0][0] == "NOWA PULA STAREGO TOKENA"
    f.check_new_pools()  # ta sama pula drugi raz - bez nowego alertu
    assert len(f.alerts.sent) == 1


def test_trending_uses_token_age_not_pool_age(tmp_path):
    """Trending pula ma 1 h, ale token ma 3 dni i byl martwy -> wybicie (wczesniej odrzucane jako za mloda pula)."""
    now = time.time()
    young = _pool("YOUNG", "WIN / SOL", "WINpump", WSOL, "meteora", now - 3600, h1=11500)
    hourly = [[now - 3600 * i, 0, 0, 0, 0, v] for i, v in enumerate([1.9e6, 5e5, 190, 120, 210, 150, 180, 90, 200])]
    f = _forensics(tmp_path, {
        "/networks/solana/trending_pools?duration=1h&page=1": {"data": [young]},
        "/networks/solana/trending_pools?duration=1h&page=2": {"data": []},
        "/networks/solana/tokens/WINpump/pools": {"data": [young, _pool("OLDW", "WIN / SOL", "WINpump", WSOL, "pumpswap", now - 80 * 3600)]},
        "/networks/solana/pools/OLDW/ohlcv": {"data": {"attributes": {"ohlcv_list": hourly}}},
    })
    f.check_trending()
    assert [r["kind"] for r in f.st["revivals"]] == ["WYBICIE MARTWEGO"] and f.st["revivals"][0]["age_h"] >= 79
