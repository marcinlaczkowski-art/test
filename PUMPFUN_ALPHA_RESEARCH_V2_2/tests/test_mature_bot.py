"""Bot DOJRZAŁE (papier): wybicie po ciszy na monetach >= 24 h z list Popularne i Najwieksi gracze."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.mature_bot import MatureBot, breakout, parser  # noqa: E402

EVM = "eip155:99901"


def bars_from(prices, vols):
    return [(p, p * 1.005, p * 0.995, p, v) for p, v in zip(prices, vols)]


QUIET = [1.0 + 0.002 * (i % 5) for i in range(21)]  # zakres ok. 1%
BREAK = QUIET + [1.05, 1.10, 1.15]
VOLS = [50] * 21 + [400, 500, 600]


def test_breakout_rules():
    assert breakout(bars_from(BREAK, VOLS))["up"] > 0.08
    assert breakout(bars_from(QUIET + [1.02, 1.03, 1.04], VOLS)) is None  # za male wybicie
    assert breakout(bars_from(BREAK, [50] * 24)) is None  # bez skoku obrotu
    noisy = [1.0, 1.3] * 10 + [1.0] + [1.5, 1.5, 1.5]
    assert breakout(bars_from(noisy, VOLS)) is None  # brak ciszy (zakres 30%)
    assert breakout(bars_from(BREAK[:10], VOLS[:10])) is None


class Alerts:
    def send(self, kind, text, **kw):
        pass


class Market:
    def __init__(self):
        self.board, self.shape, self.price = [], {}, {}

    def get(self, url):
        if "/coins/boards/" in url:
            if "movers" in url:
                return {"coins": []}
            return {"coins": [{"mint": m, "chain_id": EVM, "symbol": m[:4], "created_timestamp": (time.time() - age_h * 3600) * 1000,
                               "usd_market_cap": 80000, "holder_count": 900} for m, age_h in self.board]}
        mint = url.split("/")[5].split("?")[0]
        if "/candles/" in url:
            t0 = int(time.time()) - 24 * 300
            p, v = self.shape.get(mint, (QUIET + [1.0] * 3, [50] * 24))
            return {"candles": [{"openTimeMs": (t0 + i * 300) * 1000, "open": x, "high": x * 1.005, "low": x * 0.995, "close": x,
                                 "volumeUsd": vv} for i, (x, vv) in enumerate(zip(p, v))]}
        if mint not in self.price:
            return None
        return {"trades": [{"priceUsd": str(self.price[mint]), "blockTimeMs": time.time() * 1000}]}


def test_bot_buys_only_mature_breakouts_once(tmp_path):
    m = Market()
    m.board = [("OLDUP", 72), ("OLDFLAT", 72), ("YOUNGUP", 5)]
    m.shape = {"OLDUP": (BREAK, VOLS), "YOUNGUP": (BREAK, VOLS)}
    m.price = {"OLDUP": 1.15, "OLDFLAT": 1.0, "YOUNGUP": 1.15}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    held = {k: [p["mint"] for p in s.st["open"]] for k, s in ((s.key, s) for s in b.strats)}
    assert held == {"w1": ["OLDUP"], "w2": ["OLDUP"]}
    b.step()  # drugi sygnal tej samej monety w ciagu 2 h - bez kolejnego wejscia
    assert all(len(s.st["open"]) == 1 for s in b.strats)
    w = {x["mint"]: x for x in b.watch}
    assert "YOUNGUP" not in w and w["OLDFLAT"]["why_not"] == ["brak wybicia po ciszy"]
    m.price["OLDUP"] = 1.15 * 0.6  # -40%: bez stop-lossa pozycja trwa (do tygodnia, potem decyzja)
    b.step()
    s = next(s for s in b.strats if s.key == "w1")
    assert len(s.st["open"]) == 1 and not s.st["closed"] and not s.st["open"][0]["decide"]
    summ = json.loads((tmp_path / "maturebot_summary.json").read_text(encoding="utf-8"))
    assert "wybicie" in summ["entry_rule"] and {x["key"] for x in summ["strategies"]} == {"w1", "w2"}


# --- wariant z trendem 1 min i kolejna fala (maturewave)
from tools.mature_bot import next_wave, surge, trend_up  # noqa: E402


def m1(prices, vols):
    return [(p, p * 1.002, p * 0.998, p, v) for p, v in zip(prices, vols)]


# 60 min spokoju, 15 min wzmozonego ruchu w gore (+60%), potem 45 min spadku
PUMP_DUMP = [1.0] * 60 + [1.0 + 0.04 * i for i in range(1, 16)] + [1.6 - 0.012 * i for i in range(1, 46)]
PD_VOL = [20] * 60 + [200] * 15 + [30] * 45
# po spadku kolejna fala: 10 min plasko, potem wzrost z obrotem
WAVE = PUMP_DUMP + [1.06] * 10 + [1.06 * 1.01 ** i for i in range(1, 10)] + [1.06 * 1.01 ** 9 * 1.05]  # ostatnia swieca: +5%
WAVE_VOL = PD_VOL + [20] * 10 + [150] * 10


def test_trend_surge_and_next_wave_rules():
    b = m1(PUMP_DUMP, PD_VOL)
    assert surge(b) and not trend_up(b)
    w = m1(WAVE, WAVE_VOL)
    assert trend_up(w) and next_wave(w, max(PUMP_DUMP) * 1.002)
    assert next_wave(w, 1.0) is None  # brak spadku od szczytu - to nie kolejna fala
    assert next_wave(m1(WAVE, PD_VOL + [20] * 20), max(PUMP_DUMP)) is None  # bez obrotu


class WaveMarket(Market):
    def __init__(self):
        super().__init__()
        self.m1 = {}

    def get(self, url):
        if "/candles/" in url and "res=1m" in url:
            mint = url.split("/")[5].split("?")[0]
            p, v = self.m1[mint]
            t0 = int(time.time()) - len(p) * 60
            return {"candles": [{"openTimeMs": (t0 + i * 60) * 1000, "open": x, "high": x * 1.002, "low": x * 0.998, "close": x, "volumeUsd": vv}
                                for i, (x, vv) in enumerate(zip(p, v))]}
        return super().get(url)


def test_wave_bot_tracks_dump_and_buys_next_wave(tmp_path):
    m = WaveMarket()
    m.board = [("PD", 72)]
    m.m1 = {"PD": (PUMP_DUMP, PD_VOL)}
    m.price = {"PD": 1.06}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--wave", "--name", "maturewave"]),
                  get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    assert "PD" in b.st["board"]["waves"] and not any(s.st["open"] for s in b.strats)
    assert "śledzę" in b.watch[0]["why_not"][-1]
    m.board = []  # zniknela z list - nadal sledzona
    m.m1["PD"] = (WAVE, WAVE_VOL)
    m.price["PD"] = WAVE[-1]
    b.m1_cache.clear()
    b.step()
    assert all([p["mint"] for p in s.st["open"]] == ["PD"] for s in b.strats) and "PD" not in b.st["board"]["waves"]
    assert "kolejna fala" in b.strats[0].st["open"][0]["why"]
    summ = json.loads((tmp_path / "maturewave_summary.json").read_text(encoding="utf-8"))
    assert "kolejnej fali" in summ["entry_rule"]


def test_wave_bot_skips_breakout_in_downtrend(tmp_path):
    m = WaveMarket()
    m.board = [("UP", 72)]
    m.shape = {"UP": (BREAK, VOLS)}
    m.m1 = {"UP": ([1.2 - 0.002 * i for i in range(60)], [50] * 60)}  # 1 min: spadek
    m.price = {"UP": 1.15}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--wave"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    assert not any(s.st["open"] for s in b.strats) and "trend 1 min spadkowy" in b.watch[0]["why_not"][0]


def test_dip_bot_watches_breakout_and_buys_swing_low(tmp_path):
    from tests.test_swing import UP_WAVES, path
    m = WaveMarket()
    m.board = [("BRK", 72)]
    m.shape = {"BRK": (BREAK, VOLS)}
    m.m1 = {"BRK": ([b[3] for b in path(UP_WAVES)], [10] * 31)}  # 1 min: szczyt fali
    m.price = {"BRK": 1.6}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--dip-entry", "--name", "maturedip"]),
                  get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    assert not any(s.st["open"] for s in b.strats) and "BRK" in b.st["board"]["dips"]
    assert "obserwuję" in b.watch[0]["why_not"][0] and b.maps[0]["map"]["phase"] == "WZROST" and not b.maps[0]["buy"]
    m.m1["BRK"] = ([x[3] for x in path(UP_WAVES + [1.36, 1.39])], [10] * 43)  # dolek wahniecia
    m.price["BRK"] = 1.39
    b.m1_cache.clear()
    b.step()
    assert all([p["mint"] for p in s.st["open"]] == ["BRK"] for s in b.strats) and "BRK" not in b.st["board"]["dips"]
    summ = json.loads((tmp_path / "maturedip_summary.json").read_text(encoding="utf-8"))
    assert "DOŁKI" in summ["entry_rule"] and "swing_map" in summ



def test_week_hold_then_page_decision(tmp_path):
    m = Market()
    m.board = [("OLDUP", 72)]
    m.shape = {"OLDUP": (BREAK, VOLS)}
    m.price = {"OLDUP": 1.15}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    w1, w2 = b.strats
    for s in (w1, w2):
        s.st["open"][0]["entry_ts"] -= 8 * 86400  # po tygodniu: czeka na decyzje, nie jest sprzedawana
        s.st["open"][0]["hold_until"] -= 8 * 86400
    m.board = []
    b.step()
    assert all(s.st["open"][0]["decide"] for s in (w1, w2)) and not w1.st["closed"]
    pw, p2 = w1.st["open"][0], w2.st["open"][0]
    rows = [{"strategy": "w1", "mint": "OLDUP", "entry_ts": pw["entry_ts"], "action": "close"},
            {"strategy": "w2", "mint": "OLDUP", "entry_ts": p2["entry_ts"], "action": "hold"}]
    (tmp_path / "maturebot_DECISIONS.jsonl").write_text(chr(10).join(json.dumps(r) for r in rows), encoding="utf-8")
    b.step()
    assert not w1.st["open"] and w1.st["closed"][0]["reason"] == "zamknięta decyzją na stronie"
    assert len(w2.st["open"]) == 1 and not w2.st["open"][0]["decide"] and w2.st["open"][0]["hold_until"] > time.time() + 6 * 86400
    assert not (tmp_path / "maturebot_DECISIONS.jsonl").exists()


def test_config_server_decide(tmp_path):
    from tools.live_config_server import ConfigApp
    app = ConfigApp(tmp_path, "haslo-testowe-1", 20)
    ok = {"password": "haslo-testowe-1", "strategy": "w1", "mint": "0x50406a751c7daF490b38E4cA118243C2e3b6FaFc", "entry_ts": 1, "action": "hold"}
    assert app.decide(ok, "maturebot")[0] == 200
    assert app.decide({**ok, "password": "zle"}, "maturebot")[0] == 401
    assert app.decide({**ok, "action": "sell-all"}, "maturebot")[0] == 400
    assert app.decide(ok, "realpaper")[0] == 404
    rows = (tmp_path / "maturebot_DECISIONS.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["action"] == "hold"


def test_limits_for_week_long_holds():
    a = parser().parse_args(["--dir", "."])
    assert a.max_open == 300 and a.api_price_every == 60.0 and a.decide_after_h == 168.0 and a.max_hold_h == 0.0



def test_peak_exit_15_from_top_with_plus_5(tmp_path):
    m = Market()
    m.board = [("OLDUP", 72)]
    m.shape = {"OLDUP": (BREAK, VOLS)}
    m.price = {"OLDUP": 1.0}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--api-price-every", "0", "--peak-exit", "0.15,0.05"]),
                  get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    s = b.strats[0]
    p = s.st["open"][0]
    m.board = []
    m.price["OLDUP"] = p["entry"] * 1.40  # szczyt +40%
    b.step()
    m.price["OLDUP"] = p["entry"] * 1.40 * 0.84  # -16% od szczytu, wynik ok. +13% po kosztach
    b.step()
    w2 = b.strats[1]  # w2: ruchomy cel -20% jeszcze nie sprzedaje - sprzedaje nowe wyjscie
    assert not w2.st["open"] and "od szczytu przy wyniku" in w2.st["closed"][0]["reason"]


def test_peak_exit_not_when_below_floor(tmp_path):
    m = Market()
    m.board = [("OLDUP", 72)]
    m.shape = {"OLDUP": (BREAK, VOLS)}
    m.price = {"OLDUP": 1.0}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--api-price-every", "0", "--peak-exit", "0.15,0.05"]),
                  get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    s = b.strats[0]
    p = s.st["open"][0]
    m.board = []
    m.price["OLDUP"] = p["entry"] * 1.12  # ponizej celu +10% po kosztach - ruchomy cel nieuzbrojony
    b.step()
    m.price["OLDUP"] = p["entry"] * 1.12 * 0.84  # -16% od szczytu, ale wynik ujemny - bez sprzedazy
    b.step()
    assert s.st["open"]


def test_dip_all_buys_swing_low_without_breakout(tmp_path):
    from tests.test_swing import UP_WAVES, path
    m = WaveMarket()
    m.board = [("NOQUIET", 72), ("TOP", 72), ("YOUNG", 5)]
    m.shape = {}  # brak ciszy i wybicia na 5 min
    dip = [x[3] for x in path(UP_WAVES + [1.36, 1.39])]
    m.m1 = {"NOQUIET": (dip, [10] * len(dip)), "TOP": ([x[3] for x in path(UP_WAVES)], [10] * 31), "YOUNG": (dip, [10] * len(dip))}
    m.price = {"NOQUIET": 1.39, "TOP": 1.6, "YOUNG": 1.39}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--dip-all", "--name", "maturedip2"]),
                  get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    held = {s.key: [p["mint"] for p in s.st["open"]] for s in b.strats}
    assert held == {"w1": ["NOQUIET"], "w2": ["NOQUIET"]}, held
    w = {x["mint"]: x for x in b.watch}
    assert "YOUNG" not in w and "szczyt" in w["TOP"]["why_not"][0]
    summ = json.loads((tmp_path / "maturedip2_summary.json").read_text(encoding="utf-8"))
    assert "BEZ warunku ciszy" in summ["entry_rule"] and any(x["mint"] == "TOP" for x in summ["swing_map"])


class LiqMarket(Market):
    def __init__(self):
        super().__init__()
        self.liq = {}

    def get(self, url):
        if "dexscreener" in url:
            mint = url.rsplit("/", 1)[1]
            return {"pairs": [{"baseToken": {"address": mint}, "priceUsd": str(self.price.get(mint, 1.0)), "liquidity": {"usd": self.liq[mint]}},
                              {"baseToken": {"address": "OTHER"}, "priceUsd": "999", "liquidity": {"usd": 1e9}}]} if mint in self.liq else {"pairs": []}
        return super().get(url)


def test_liquidity_entry_filter_and_exit(tmp_path):
    m = LiqMarket()
    m.board = [("OLDUP", 72), ("THIN", 72)]
    m.shape = {"OLDUP": (BREAK, VOLS), "THIN": (BREAK, VOLS)}
    m.price = {"OLDUP": 1.15, "THIN": 1.15}
    m.liq = {"OLDUP": 50000, "THIN": 4000}  # para innej monety (999, ogromna plynnosc) - pomijana
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--api-price-every", "0",
                                                 "--min-liq-usd", "10000", "--exit-liq-usd", "3000", "--liq-check-s", "0"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    assert all([p["mint"] for p in s.st["open"]] == ["OLDUP"] for s in b.strats)
    assert "płynność $4.0k" in {x["mint"]: x for x in b.watch}["THIN"]["why_not"][0]
    m.board, m.liq["OLDUP"] = [], 2000  # pula prawie pusta -> zamkniecie po ostatniej cenie
    b.step()
    c = b.strats[0].st["closed"][0]
    assert not b.strats[0].st["open"] and c["reason"].startswith("brak płynności") and c["result"] > -0.2


def test_dead_pool_is_total_loss(tmp_path):
    m = LiqMarket()
    m.board = [("OLDUP", 72)]
    m.shape = {"OLDUP": (BREAK, VOLS)}
    m.price = {"OLDUP": 1.15}
    m.liq = {"OLDUP": 50000}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--api-price-every", "0",
                                                 "--min-liq-usd", "10000", "--exit-liq-usd", "3000", "--liq-check-s", "0"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    m.board, m.liq["OLDUP"] = [], 20
    b.step()
    assert b.strats[0].st["closed"][0]["result"] < -0.99


def osc_path(n=180, end_up=0.03):
    """Moneta falujaca: fala +-15% co 20 min, koniec w dolku z odbiciem."""
    import math
    xs = [1.0 + 0.15 * math.sin(2 * math.pi * i / 20 - math.pi / 2) for i in range(n)]  # i % 20 == 0 -> dolek 0.85
    return xs + [0.85 * (1 + end_up)]


def test_osc_signal_rules():
    from tools.swing import osc_signal
    sig, why = osc_signal(m1(osc_path(), [10] * 181))
    assert sig and sig["swings"] >= 6 and sig["pos"] <= 0.25 and sig["tp1"] > sig["price"] and sig["stop"] < sig["lo"], why
    top = osc_path()[:-11]  # konczy sie przy szczycie fali
    assert osc_signal(m1(top, [10] * len(top)))[0] is None
    flat = [1.0 + 0.01 * (i % 3) for i in range(181)]
    assert "wahnięć" in osc_signal(m1(flat, [10] * 181))[1]


def test_osc_bot_buys_bottom_and_takes_target_or_range_break(tmp_path):
    m = WaveMarket()
    m.board = [("OSC", 72), ("OSC2", 72)]
    p = osc_path()
    m.m1 = {"OSC": (p, [10] * len(p)), "OSC2": (p, [10] * len(p))}
    m.price = {"OSC": 0.8755, "OSC2": 0.8755}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--api-price-every", "0", "--osc", "--name", "matureosc",
                                                 "--strategies", "o1,o2", "--take-profit", "100", "--max-hold-h", "2"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    o1 = next(s for s in b.strats if s.key == "o1")
    assert sorted(x["mint"] for x in o1.st["open"]) == ["OSC", "OSC2"] and all(x["osc"]["tp"] > x["entry"] for x in o1.st["open"])
    m.board = []
    m.price["OSC"] = 1.10  # o1 cel ok. +0,6 x 35%; o2 cel 75% zakresu ok. 1.075
    m.price["OSC2"] = 0.75  # 7% pod dolkiem 0.85 -> zakres pekl
    b.step()
    r = {(s.key, c["mint"]): c["reason"] for s in b.strats for c in s.st["closed"]}
    assert r[("o1", "OSC")] == "cel falowania" and r[("o2", "OSC")] == "cel falowania"
    assert r[("o1", "OSC2")].startswith("zakres pękł") and not any(s.st["open"] for s in b.strats)
    summ = json.loads((tmp_path / "matureosc_summary.json").read_text(encoding="utf-8"))
    assert "FALOWANIE" in summ["entry_rule"]


def test_reset_file_archives_and_clears(tmp_path):
    m = Market()
    m.board = [("OLDUP", 72)]
    m.shape = {"OLDUP": (BREAK, VOLS)}
    m.price = {"OLDUP": 1.15}
    b = MatureBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--name", "maturedip"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    assert all(s.st["open"] for s in b.strats)
    (tmp_path / "maturedip_RESET").write_text("1")
    m.board = []
    b.step()
    assert not any(s.st["open"] or s.st["closed"] for s in b.strats) and not (tmp_path / "maturedip_RESET").exists()
    assert list((tmp_path / "archive").glob("maturedip-*/maturedip_state.json"))
    assert json.loads((tmp_path / "maturedip_summary.json").read_text(encoding="utf-8"))["strategies"][0]["open"] == []
