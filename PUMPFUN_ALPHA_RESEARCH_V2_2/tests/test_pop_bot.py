"""Bot POPULARNE (papier): mlode monety z listy Popularne, parametry inwestycji, trend rosnacy, ponowne kupno bez karencji."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.pop_bot import PopBot, basic_check, board_coins, parser  # noqa: E402
from tools.trend import activity, candles_to_bars, is_rising, trend_features  # noqa: E402

SOL = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
BSC = "eip155:56"


def candles(prices, step=300):
    t0 = int(time.time()) - len(prices) * step
    return [{"openTimeMs": (t0 + i * step) * 1000, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "volumeUsd": 500}
            for i, p in enumerate(prices)]


UP = [1.03 ** i for i in range(30)]  # szybka: +3% na swiece 5 min
DOWN = [2 - 0.03 * i for i in range(30)]
SLOW = [1 + 0.001 * i for i in range(30)]  # rosnie, ale wolno (zakres 1 h ok. 3%)


class Alerts:
    def send(self, kind, text, **kw):
        pass


class Market:
    def __init__(self):
        self.price, self.board, self.shape, self.calls, self.res = {}, [], {}, [], []

    def get(self, url):
        self.calls.append(url)
        if "/coins/boards/trending" in url:
            return {"coins": [{"mint": m, "chain_id": ch, "symbol": m[:4], "created_timestamp": (time.time() - age_h * 3600) * 1000,
                               "usd_market_cap": 80000, "volume_1h_usd": 20000, "canonical_pool_liquidity_usd": 30000,
                               "holder_count": 400, "top10_share_bps": 2500, "security_verdict": {"verdict": "allow"}}
                              for m, ch, age_h in self.board]}
        mint = url.split("/")[5].split("?")[0]
        if "/candles/" in url:
            self.res.append(url.split("res=")[1].split("&")[0])
            step = {"1m": 60, "5m": 300}[self.res[-1]]
            shape = self.shape.get(mint, UP)
            return {"candles": candles(shape * (5 if step == 60 and len(shape) >= 30 else 1), step)}
        if mint not in self.price:
            return None
        return {"trades": [{"priceUsd": str(self.price[mint]), "blockTimeMs": time.time() * 1000}]}


def _bot(tmp_path, *args):
    m = Market()
    b = PopBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", *args]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    return b, m


def S(b, key):
    return next(x for x in b.strats if x.key == key).st


def test_trend_labels():
    up, down = trend_features(candles_to_bars(candles(UP))), trend_features(candles_to_bars(candles(DOWN)))
    assert up["label"] == "ROSNĄCY" and up["score"] == 6 and is_rising(up)
    assert down["label"] == "SPADKOWY" and not is_rising(down)
    assert trend_features(candles_to_bars(candles(UP[:10]))) is None  # za malo swiec
    spike = trend_features(candles_to_bars(candles([1.0] * 20 + [1.2, 1.5, 2.0, 2.6, 3.0])))
    assert spike["overheated"] and not is_rising(spike)


def test_activity():
    act = activity(candles_to_bars(candles(UP)))
    assert act["n"] == 12 and act["active"] == 12 and act["range"] > 0.25
    assert activity(candles_to_bars(candles(SLOW)))["range"] < 0.05
    assert activity(candles_to_bars(candles(UP[:5]))) is None


def test_bars_fill_gaps_and_merge():
    c = candles([1, 2, 3])
    c[2]["openTimeMs"] += 600 * 1000  # luka 10 min
    bars = candles_to_bars(c, 300)
    assert len(bars) == 5 and bars[2][3] == 2 and bars[2][4] == 0.0
    assert len(candles_to_bars(candles([1, 2, 3, 4], step=60), 300)) <= 2


def test_basic_check():
    a = parser().parse_args([])
    now = time.time()
    young = {"created_timestamp": (now - 3 * 3600) * 1000, "usd_market_cap": 80000, "volume_1h_usd": 20000}
    assert basic_check(young, a, now)[1] == []
    old = {**young, "created_timestamp": (now - 13 * 3600) * 1000}
    assert "starsza niż 12 h" in basic_check(old, a, now)[1]
    thin = {**young, "volume_1h_usd": 2000, "canonical_pool_liquidity_usd": 3000, "top10_share_bps": 8000, "security_verdict": {"verdict": "deny"}}
    assert len(basic_check(thin, a, now)[1]) == 4
    assert board_coins({"coins": [{"mint": "A", "chain_id": SOL}, {"mint": "B"}]}, 30) == [(1, {"mint": "A", "chain_id": SOL})]


def test_buys_young_rising_skips_old_and_falling(tmp_path):
    b, m = _bot(tmp_path)
    m.board = [("YNG", BSC, 7.0), ("OLD", SOL, 30.0), ("FAL", SOL, 2.0), ("SLW", SOL, 3.0)]
    m.shape.update(FAL=DOWN, SLW=SLOW)
    m.price.update(YNG=1.0, OLD=1.0, FAL=1.0, SLW=1.0)
    b.step()
    for k in ("v0", "v3"):
        assert [(p["mint"], p["chain"]) for p in S(b, k)["open"]] == [("YNG", BSC)]
    s = json.loads((tmp_path / "popbot_summary.json").read_text(encoding="utf-8"))
    w = {x["mint"]: x for x in s["watch"]}
    assert set(w) == {"YNG", "FAL", "SLW"} and w["YNG"]["buy"] and w["FAL"]["why_not"][0].startswith("trend SPADKOWY")
    assert w["SLW"]["why_not"][0].startswith("wolna") and w["YNG"]["move"]["active"] == 12
    assert s["bot"] == "popbot" and [x["key"] for x in s["strategies"]] == ["v0", "v3"]
    assert not any("/candles/" in u and "OLD" in u for u in m.calls)  # stare monety bez pobierania swiec


def test_rebuys_after_sale_while_trend_rising_no_cooldown(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0")
    m.board = [("YNG", SOL, 5.0)]
    m.price["YNG"] = 1.0
    b.step()
    m.price["YNG"] = 1.2  # +10% po kosztach -> sprzedaz (w tym samym cyklu juz nie kupuje)
    b.step()
    st = S(b, "v0")
    assert len(st["closed"]) == 1 and not st["open"]
    b.step()  # nastepny odczyt listy: trend nadal rosnie -> ponowne kupno, bez karencji
    assert len(st["open"]) == 1 and st["open"][0]["entry"] == 1.2
    m.price["YNG"] = 1.45
    m.shape["YNG"] = DOWN
    b.step()  # sprzedaz; trend spadkowy - bez ponownego kupna
    b.step()
    assert len(st["closed"]) == 2 and not st["open"]


def test_holds_position_after_coin_gets_older(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0")
    m.board = [("YNG", SOL, 11.9)]
    m.price["YNG"] = 1.0
    b.step()
    m.board = [("YNG", SOL, 12.5)]
    m.price["YNG"] = 0.8
    b.step()
    assert S(b, "v0")["open"] and S(b, "v0")["open"][0]["unreal"] < 0


def test_short_hold_sells_after_time_limit(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0", "--max-hold-h", "0.0001")
    assert parser().parse_args([]).max_hold_h == 2.0  # domyslnie najwyzej 2 h w pozycji
    m.board = [("YNG", SOL, 5.0)]
    m.price["YNG"] = 1.0
    m.shape["YNG"] = UP
    b.step()
    time.sleep(0.5)
    m.board, m.price["YNG"] = [], 0.9
    b.step()
    st = S(b, "v0")
    assert not st["open"] and st["closed"][0]["reason"] == "limit czasu" and st["closed"][0]["result"] < 0


def test_board_read_not_every_cycle_and_unavailable(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0")
    b.a.board_every = 60
    m.board = []
    b.step()
    b.step()
    assert sum("/boards/" in u for u in m.calls) == 1 and not S(b, "v0")["open"]


def test_fast_variant_separate_files_and_1m_candles(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0", "--name", "popfast", "--res", "1m", "--interval", "5")
    m.board = [("YNG", SOL, 5.0)]
    m.price["YNG"] = 1.0
    b.step()
    assert set(m.res) == {"1m"} and S(b, "v0")["open"]
    s = json.loads((tmp_path / "popfast_summary.json").read_text(encoding="utf-8"))
    assert s["bot"] == "popfast" and s["res"] == "1m" and s["win_short"] == "4 min" and s["watch"][0]["move"]["n"] == 60
    assert (tmp_path / "popfast_state.json").exists() and not (tmp_path / "popbot_summary.json").exists()


def test_young_coin_uses_available_bars_and_records_listing(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0", "--name", "popfast", "--res", "1m")
    m.board = [("OLD", SOL, 30.0)]
    b.step()  # pierwszy odczyt listy - monety z niego sa "przed startem bota"
    m.board = [("NEW", SOL, 0.4)]
    m.shape["NEW"] = UP[:25]  # tylko 25 swiec 1 min - mniej niz godzina
    m.price["NEW"] = 1.0
    b.step()
    w = json.loads((tmp_path / "popfast_summary.json").read_text(encoding="utf-8"))["watch"][0]
    assert w["buy"] and w["move"]["n"] <= 25 and w["listed"]["age_h"] == 0.4 and not w["listed"]["at_start"]
