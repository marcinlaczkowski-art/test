"""radar: reguly wykrywania na odtworzonych przypadkach (zielone kolko, SLOP, geeg), swiatla, skutecznosc, pelny cykl z falszywym API."""
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.radar import Radar, classify, outcome_stats, parser, signal, snapshot  # noqa: E402

CFG = {k.replace("-", "_"): v for k, v in vars(parser().parse_args([])).items()}
C = {k: CFG[k] for k in ("rise_m5", "rise_h1", "crowd_h1", "crowd_m5", "dead_h", "dead_vol_h", "revival_vol_h1", "young_h",
                         "pump_mc", "jump_m5", "jump_vol_m5")}
NOW = 2_000_000_000


def _pair(mint, mc, pc_m5=0, pc_h1=0, vol_m5=0, vol_h1=0, vol_h24=0, buys_m5=0, sells_m5=0, buys_h1=0, sells_h1=0, liq=None,
          created=NOW - 600, dex="raydium", quote="SOL"):
    return {"pairAddress": "PAIR_" + mint[:4], "dexId": dex, "baseToken": {"address": mint, "symbol": mint[:4]},
            "quoteToken": {"address": "Q", "symbol": quote}, "priceUsd": "0.001", "marketCap": mc,
            "liquidity": {"usd": liq if liq is not None else mc * 0.2},
            "txns": {"m5": {"buys": buys_m5, "sells": sells_m5}, "h1": {"buys": buys_h1, "sells": sells_h1}},
            "volume": {"m5": vol_m5, "h1": vol_h1, "h6": vol_h1, "h24": vol_h24}, "priceChange": {"m5": pc_m5, "h1": pc_h1, "h6": pc_h1},
            "pairCreatedAt": created * 1000}


def test_green_circle_is_revival():
    """30.11 23:35: token 27 h, wczesniej ok. $40/h obrotu, wieloryb + boty: +1300% w 1 h, $42k obrotu."""
    s = snapshot(_pair("GREEN", 29000, pc_m5=1300, pc_h1=1300, vol_m5=30000, vol_h1=42000, vol_h24=43000, buys_m5=60, buys_h1=60), NOW)
    types_ = [t for t, _ in classify(s, 27.0, (43000 - 42000) / 23, [], NOW, C)]
    assert "WYBICIE MARTWEGO" in types_ and "SKOK 5 MIN" in types_ and "PUMP PO STARCIE" not in types_


def test_slop_and_geeg_are_launch_pumps():
    """SLOP: 5 min po starcie na stonk.fun MC ~$163k; geeg: ~11 min po starcie MC ~$30k i rosnie, tysiace zakupow."""
    slop = snapshot(_pair("SLOP", 163000, pc_m5=80, pc_h1=900, vol_m5=60000, vol_h1=150000, vol_h24=150000, buys_m5=400, buys_h1=900), NOW)
    assert "PUMP PO STARCIE" in [t for t, _ in classify(slop, 5 / 60, None, [], NOW, C)]
    geeg = snapshot(_pair("geeg", 31000, pc_m5=25, pc_h1=400, vol_m5=20000, vol_h1=60000, vol_h24=60000, buys_m5=300, buys_h1=1500), NOW)
    assert [t for t, _ in classify(geeg, 0.2, None, [], NOW, C)] == ["PUMP PO STARCIE"]


def test_quiet_and_small_tokens_do_not_fire():
    quiet = snapshot(_pair("QUIET", 50000, pc_m5=2, pc_h1=10, vol_m5=500, vol_h1=5000, vol_h24=90000, buys_h1=100), NOW)
    assert classify(quiet, 40, 4000, [], NOW, C) == []
    tiny = snapshot(_pair("TINY", 8000, pc_m5=200, pc_h1=500, vol_m5=3000, vol_h1=5000, buys_m5=90, buys_h1=400), NOW)
    assert classify(tiny, 0.1, None, [], NOW, C) == []  # za maly MC i obrot
    # stary, ale nie martwy token, ktory rosnie - to nie jest wybicie martwego
    busy = snapshot(_pair("BUSY", 900000, pc_m5=5, pc_h1=200, vol_m5=50000, vol_h1=400000, vol_h24=3_000_000, buys_h1=5000), NOW)
    assert "WYBICIE MARTWEGO" not in [t for t, _ in classify(busy, 200, (3_000_000 - 400_000) / 23, [], NOW, C)]


def test_growth_from_own_history_counts_as_rise():
    """DexScreener moze jeszcze nie pokazywac zmiany %, ale nasza historia widzi x2 w 5 min."""
    s = snapshot(_pair("HIST", 60000, pc_m5=0, pc_h1=0, vol_h1=30000, vol_h24=30000, buys_m5=100, buys_h1=400), NOW)
    assert "PUMP PO STARCIE" in [t for t, _ in classify(s, 0.5, None, [[NOW - 300, 25000]], NOW, C)]


def test_signal_colors():
    s = snapshot(_pair("X", 100000, pc_m5=10, buys_m5=50, sells_m5=20), NOW)
    assert signal({"promo": []}, s, {"max_mc": 100000})[0] == "grn"
    assert signal({"promo": ["boost"]}, s, {"max_mc": 100000})[0] == "yel"
    assert signal({"promo": []}, s, {"max_mc": 200000})[0] == "red"  # 50% pod szczytem od wykrycia
    assert signal({"promo": [], "forensics": {"score": 9}}, s, {"max_mc": 100000})[0] == "red"
    dump = snapshot(_pair("D", 100000, pc_m5=-30, buys_m5=10, sells_m5=60), NOW)
    assert signal({"promo": []}, dump, {"max_mc": 100000})[0] == "red"


def test_outcome_stats():
    ev = [{"type": "WYBICIE MARTWEGO", "mc0": 100, "mc_15": 150, "mc_60": 40, "max_mc": 300},
          {"type": "WYBICIE MARTWEGO", "mc0": 100, "mc_15": 90, "mc_60": 120, "max_mc": 130},
          {"type": "SKOK 5 MIN", "mc0": 100}]
    st = outcome_stats(ev)
    assert st["WYBICIE MARTWEGO"]["n"] == 2 and st["WYBICIE MARTWEGO"]["peak_ge_2"] == 0.5 and st["WYBICIE MARTWEGO"]["down_50_at_60"] == 0.5
    assert st["SKOK 5 MIN"] == {"n": 0}


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.health, self.calls = routes, {}, []

    def get(self, src, url, gap):
        self.calls.append(url)
        for k, v in self.routes.items():
            if k in url:
                return v(url) if callable(v) else v
        return None


class FakeAlerts:
    def __init__(self):
        self.sent, self.recent = [], []

    def send(self, kind, text, **kw):
        self.sent.append((kind, text))


def test_full_cycle_detects_and_tracks_outcome(tmp_path):
    """Zielone kolko wchodzi z GeckoTerminal (nowa pula Raydium), radar pobiera cene z DexScreener, ustala wiek z najstarszej
    puli (stonk.fun, ktorej DexScreener nie zna), zglasza WYBICIE i pozniej dopisuje wynik."""
    now = time.time()
    mint = "G4wWqsmXAaadNr1WaQrbjCxhnfmix8ngFTTHg6NEak7E"
    stonk = "6GmAFSYs4gk3FDao5FzzySQpPZaWsa4rUJHacpMpUNgx"
    gpool = {"attributes": {"address": "RAY", "name": "STONK / X", "pool_created_at": "2026-11-30T22:35:52Z"},
             "relationships": {"base_token": {"data": {"id": "solana_" + mint}}, "quote_token": {"data": {"id": "solana_" + stonk}},
                               "dex": {"data": {"id": "raydium"}}}}
    old_pool = {"attributes": {"address": "OLD", "pool_created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 27 * 3600)),
                               "volume_usd": {"h24": "43000", "h1": "42000"}}}
    price = {"mc": 29000}
    routes = {
        "trending_pools": {"data": []}, "new_pools?page=1": {"data": [gpool]}, "new_pools?page=2": {"data": []},
        f"/tokens/{mint}/pools": {"data": [old_pool]},
        "/token-pairs/v1/solana/": [_pair(mint, 29000, created=int(now - 60), vol_h1=1000, vol_h24=1000)],
        "/tokens/v1/solana/": lambda url: [_pair(mint, price["mc"], pc_m5=1300, pc_h1=1300, vol_m5=30000, vol_h1=42000, vol_h24=43000,
                                                 buys_m5=60, buys_h1=60, created=int(now - 60))],
        "token-boosts": [], "token-profiles": [],
    }
    a = parser().parse_args(["--dir", str(tmp_path)])
    r = Radar(tmp_path, a, http=FakeHttp(routes), alerts=FakeAlerts())
    r.feed_gecko()
    assert mint in r.st["tokens"]
    r.poll(10)
    kinds = [e["type"] for e in r.st["events"]]
    assert "WYBICIE MARTWEGO" in kinds and r.st["tokens"][mint]["age_h"] > 26
    assert any(k == "WYBICIE MARTWEGO" for k, _ in r.alerts.sent)
    # 61 min pozniej: cena spadla - wynik zapisany, swiatlo czerwone
    for e in r.st["events"]:
        e["ts"] -= 3700
    price["mc"] = 9000
    r.due[mint] = 0
    r.poll(10)
    e = next(x for x in r.st["events"] if x["type"] == "WYBICIE MARTWEGO")
    assert e["mc_60"] == 9000 and e["sig"] == "red"
    r.save()
    assert (tmp_path / "radar_summary.json").exists()
    # bez ponownego alertu dla tego samego zdarzenia
    assert sum(k == "WYBICIE MARTWEGO" for k, _ in r.alerts.sent) == 1


def test_forensics_feed_marks_bundled_launch_red(tmp_path):
    import json
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"updated_at_ms": time.time() * 1000, "launches": [
        {"mint": "Bxpump", "ts": time.time() - 60, "creator": "C", "score": 11, "bundle_pct": 40, "dispersal_recipients_n": 0, "why": []}]}))
    a = parser().parse_args(["--dir", str(tmp_path)])
    r = Radar(tmp_path, a, http=FakeHttp({}), alerts=FakeAlerts())
    r.feed_forensics()
    t = r.st["tokens"]["Bxpump"]
    s = snapshot(_pair("Bxpump", 50000, pc_m5=60, buys_m5=200), time.time())
    assert signal(t, s, {"max_mc": 50000})[0] == "red"
    assert types.SimpleNamespace  # uzycie importu


def test_jump_is_always_a_warning():
    s = snapshot(_pair("J", 100000, pc_m5=80, buys_m5=300, sells_m5=50), NOW)
    lvl, why = signal({"promo": []}, s, {"type": "SKOK 5 MIN", "max_mc": 100000})
    assert lvl == "red" and "szczyt" in why[0]


def test_dead_launches_are_pruned_and_not_readded(tmp_path):
    a = parser().parse_args(["--dir", str(tmp_path)])
    r = Radar(tmp_path, a, http=FakeHttp({}), alerts=FakeAlerts())
    now = time.time()
    t = r.add("DEADpump", "pump.fun")
    t["added"], t["last"], t["max_mc"] = now - 1300, {"mc": 4000}, 4000
    live = r.add("LIVEpump", "pump.fun")
    live["added"], live["last"], live["max_mc"] = now - 1300, {"mc": 40000}, 40000
    r.prune(now)
    assert "DEADpump" not in r.st["tokens"] and "LIVEpump" in r.st["tokens"]
    assert r.add("DEADpump", "pump.fun") is None            # lista launchy go nie przywraca
    assert r.add("DEADpump", "gecko trending 5m") is not None  # ale ruch z innego zrodla tak


def test_hot_tokens_are_polled_first(tmp_path):
    a = parser().parse_args(["--dir", str(tmp_path)])
    r = Radar(tmp_path, a, http=FakeHttp({}), alerts=FakeAlerts())
    now = time.time()
    small = r.add("SMALL", "pump.fun"); small["max_mc"] = 3000
    big = r.add("BIG", "pump.fun"); big["max_mc"] = 50000
    r.ev_by_mint = {"HOT": [{"ts": now - 60}]}
    hot = r.add("HOT", "gecko trending 5m")
    assert [r.priority(x, now) for x in (hot, big, small)] == [0, 1, 2]
    assert [r.interval(x, now) for x in (hot, big, small)] == [30, 60, 180]
