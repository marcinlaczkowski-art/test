"""Bot TRZYMA SIE (papier): strategie v0/v1/v3 rownolegle - +10% po kosztach, ponowne wejscia, ruchomy cel."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.hold_bot import HoldBot, net_return, parser, stats, tp_price  # noqa: E402


class Alerts:
    def __init__(self):
        self.sent, self.recent = [], []

    def send(self, kind, text, **kw):
        self.sent.append((kind, text))


def candles(prices, step=300):
    t0 = int(time.time()) - len(prices) * step
    return [{"openTimeMs": (t0 + i * step) * 1000, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "volumeUsd": 500}
            for i, p in enumerate(prices)]


UP = [1 + 0.02 * i for i in range(30)]
DOWN = [2 - 0.03 * i for i in range(30)]


class Market:
    """Falszywe API pump.fun: cena i ksztalt swiec (trend) ustawiane w tescie."""
    def __init__(self):
        self.price, self.shape = {}, {}

    def get(self, url):
        if "/candles/" in url:
            mint = url.split("/candles/")[1].split("/")[1].split("?")[0]
            return {"candles": candles(self.shape.get(mint, UP))}
        mint = url.split("/trades/")[1].split("/")[1].split("?")[0]
        if mint not in self.price:
            return None
        return {"trades": [{"priceUsd": str(self.price[mint]), "blockTimeMs": time.time() * 1000}]}


def _bot(tmp_path, *args, events=()):
    (tmp_path / "radar_summary.json").write_text(json.dumps({"events": list(events)}))
    m = Market()
    b = HoldBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), *args]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    return b, m


SOL = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"


def _ev(mint, typ="TRZYMA SIĘ", age=60, chain=SOL):
    return {"type": typ, "mint": mint, "ts": int(time.time() - age), "chain": chain, "symbol": mint[:4], "reason": "test"}


def test_math():
    assert abs(net_return(1.0, 1.0, 0.03) - (0.97 / 1.03 - 1)) < 1e-12
    t = tp_price(1.0, 0.10, 0.03)
    assert abs(net_return(1.0, t, 0.03) - 0.10) < 1e-12 and 1.16 < t < 1.17  # +10% po kosztach = ok. +16,8% ceny


def S(b, key):
    return next(x for x in b.strats if x.key == key).st


def test_enters_only_hold_signals_once(tmp_path):
    b, m = _bot(tmp_path, events=[_ev("AAA"), _ev("BBB", typ="SKOK 5 MIN"), _ev("OLD", age=7200)])
    m.price.update(AAA=1.0, BBB=1.0, OLD=1.0)
    b.step()
    for k in ("v0", "v1", "v3"):  # kazda strategia wchodzi w ten sam sygnal
        assert [p["mint"] for p in S(b, k)["open"]] == ["AAA"]
    b.step()  # ten sam sygnal drugi raz - bez nowej pozycji
    assert len(S(b, "v0")["open"]) == 1


def test_one_price_call_per_token_per_cycle(tmp_path):
    b, m = _bot(tmp_path, events=[_ev("AAA")])
    m.price["AAA"] = 1.0
    calls = []
    get = b.get
    b.get = lambda u: calls.append(u) or get(u)
    b.step()
    assert len(calls) == 1


def test_takes_profit_after_costs_and_holds_on_drop(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0", events=[_ev("AAA"), _ev("CCC")])
    m.price.update(AAA=1.0, CCC=1.0)
    b.step()
    st = S(b, "v0")
    m.price.update(AAA=1.12, CCC=0.40)  # +12% ceny to jeszcze strata po kosztach; -60% - trzymamy
    b.step()
    assert {p["mint"] for p in st["open"]} == {"AAA", "CCC"} and not st["closed"]
    m.price["AAA"] = 1.17  # > +16,8% ceny = +10% po kosztach
    b.step()
    assert [c["mint"] for c in st["closed"]] == ["AAA"] and st["closed"][0]["result"] >= 0.10
    ccc = st["open"][0]
    assert ccc["mint"] == "CCC" and ccc["unreal"] < -0.6 and ccc["min"] == 0.40
    m.price["CCC"] = 1.2  # odrobil - sprzedaz
    b.step()
    assert not st["open"] and len(st["closed"]) == 2
    s = json.loads((tmp_path / "holdbot_summary.json").read_text())
    v0 = s["strategies"][0]
    assert s["mode"] == "PAPIER" and v0["key"] == "v0" and v0["stats"]["closed"] == 2 and v0["stats"]["win_rate"] == 1.0
    assert v0["rules"]["stop_loss"] is None and v0["rules"]["reentry"] is None
    m.price["AAA"] = 0.9  # v0 nie wchodzi ponownie
    b.step()
    assert not st["open"]


def test_reentry_on_continued_rise_without_pullback(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v1", events=[_ev("AAA")])
    st = S(b, "v1")
    m.price["AAA"] = 1.0
    b.step()
    m.price["AAA"] = 1.2  # +10% po kosztach -> sprzedaz
    b.step()
    assert not st["open"] and st["closed"][0]["result"] > 0
    m.price["AAA"] = 1.25  # cena rosnie dalej bez cofniecia, trend rosnacy -> ponowne wejscie
    b.step()
    assert st["open"] and st["open"][0]["reentry"] and st["open"][0]["entry"] == 1.25


def test_reentry_after_dip_below_first_entry_when_new_wave(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v1", events=[_ev("AAA")])
    st = S(b, "v1")
    m.price["AAA"] = 1.0
    b.step()
    m.price["AAA"] = 1.2
    m.shape["AAA"] = DOWN
    b.step()
    m.price["AAA"] = 0.8  # dolek ponizej pierwszego wejscia, trend spadkowy -> czekamy
    b.step()
    assert not st["open"]
    m.shape["AAA"] = UP  # nowa fala w gore -> ponowne wejscie
    b.step()
    assert st["open"] and st["open"][0]["entry"] == 0.8


def test_reentry_after_timeout_only_when_trend_rising(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0,v1", "--max-hold-h", "0.0001", events=[_ev("AAA")])
    m.price["AAA"] = 1.0
    m.shape["AAA"] = DOWN
    b.step()
    time.sleep(0.5)
    m.price["AAA"] = 1.05  # limit czasu, zamkniecie ze strata po kosztach
    b.step()
    st = S(b, "v1")
    assert st["closed"][0]["result"] < 0 and st["closed"][0]["reason"] == "limit czasu"
    b.step()
    assert not st["open"]  # trend spadkowy
    m.shape["AAA"] = UP
    b.step()
    assert st["open"] and not S(b, "v0")["open"]  # v0 nigdy nie wchodzi ponownie


def test_trailing_target(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v3", events=[_ev("AAA")])
    st = S(b, "v3")
    m.price["AAA"] = 1.0
    b.step()
    m.price["AAA"] = 1.2  # +10% po kosztach - v3 jeszcze nie sprzedaje
    b.step()
    assert st["open"] and st["open"][0]["tp_hit"]
    m.price["AAA"] = 3.0  # rosnie dalej
    b.step()
    m.price["AAA"] = 2.8  # -7% od szczytu - nadal trzyma
    b.step()
    assert st["open"]
    m.shape["AAA"] = DOWN
    m.price["AAA"] = 2.6  # -13% od szczytu -> sprzedaz
    b.step()
    assert not st["open"] and st["closed"][0]["result"] > 1.0 and st["closed"][0]["reason"].startswith("ruchomy cel")
    b.step()
    assert not st["open"]  # trend spadkowy - bez ponownego wejscia
    m.shape["AAA"] = UP
    b.step()
    assert st["open"] and st["open"][0]["reentry"]


def test_trailing_never_sells_below_tp_level(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v3", events=[_ev("AAA")])
    st = S(b, "v3")
    m.price["AAA"] = 1.0
    b.step()
    m.price["AAA"] = 1.25
    b.step()
    m.price["AAA"] = 1.18  # -5,6% od szczytu, nadal powyzej poziomu +10% (ok. 1.168) - trzyma
    b.step()
    assert st["open"]
    m.price["AAA"] = 1.16  # ponizej poziomu +10% -> sprzedaz
    b.step()
    assert not st["open"]


def test_migrates_old_state_to_v0(tmp_path):
    (tmp_path / "holdbot_state.json").write_text(json.dumps({"open": [], "closed": [{"mint": "X", "chain": SOL, "entry_ts": 0,
                                                             "exit_ts": 1, "entry": 1, "exit": 1.2, "result": 0.1}],
                                                             "seen_events": [], "started": 5}))
    b, m = _bot(tmp_path)
    assert S(b, "v0")["closed"][0]["mint"] == "X" and not S(b, "v1")["closed"] and "closed" not in b.st


def test_no_price_no_entry_and_stats(tmp_path):
    b, m = _bot(tmp_path, events=[_ev("NOPRICE")])
    b.step()
    assert not S(b, "v0")["open"]
    st = stats([{"result": 0.1, "entry_ts": 0, "exit_ts": 3600}], [{"unreal": -0.5, "reentry": True}], 10)
    assert st["realized_usd"] == 1.0 and st["unrealized_usd"] == -5.0 and st["equity_usd"] == -4.0 and st["open_underwater"] == 1
    assert st["entries"] == 2 and st["reentries"] == 1 and st["per_entry"] == -0.2


def test_dip_rebound_function():
    from tools.trend import dip_rebound
    bar = lambda p: (p, p * 1.001, p * 0.999, p, 100)
    up = [bar(1 + 0.01 * i) for i in range(30)]
    assert not dip_rebound(up)["ok"]  # sam wzrost - brak dolka
    dip_then_up = [bar(1.3)] * 10 + [bar(1.3 - 0.03 * i) for i in range(1, 8)] + [bar(1.09), bar(1.12), bar(1.15)]
    r = dip_rebound(dip_then_up)
    assert r["ok"] and r["drop"] < -0.05 and r["up"] >= 0.02
    still_falling = [bar(1.3)] * 10 + [bar(1.3 - 0.03 * i) for i in range(1, 12)]
    assert not dip_rebound(still_falling)["ok"]


def test_holddip_reenters_only_after_dip_and_rebound(tmp_path):
    shape = {"AAA": [1.0] * 40}

    def get(url):
        mint = url.split("/")[5].split("?")[0]
        if "/candles/" in url:
            t0 = int(time.time()) - len(shape[mint]) * 15
            return {"candles": [{"openTimeMs": (t0 + i * 15) * 1000, "open": p, "high": p * 1.001, "low": p * 0.999, "close": p,
                                 "volumeUsd": 100} for i, p in enumerate(shape[mint])]}
        return {"trades": [{"priceUsd": str(price[mint]), "blockTimeMs": time.time() * 1000}]}
    price = {"AAA": 1.0}
    (tmp_path / "radar_summary.json").write_text(json.dumps({"events": [_ev("AAA")]}))
    b = HoldBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--name", "holddip", "--strategies", "v0,d1",
                                               "--res", "15s"]), get=get, alerts=Alerts())
    b.trend_ttl = 0
    b.step()
    price["AAA"] = 1.2  # +10% po kosztach -> sprzedaz
    shape["AAA"] = [1.0 + 0.01 * i for i in range(21)]
    b.step()
    d1 = S(b, "d1")
    assert not d1["open"] and len(d1["closed"]) == 1
    b.step()
    assert not d1["open"]  # trend nadal rosnie, ale bez dolka - nie kupuje zaraz po sprzedazy
    shape["AAA"] = [1.2] * 10 + [1.2 - 0.03 * i for i in range(1, 8)] + [1.01, 1.04, 1.07]
    price["AAA"] = 1.07
    b.step()
    assert d1["open"] and d1["open"][0]["reentry"] and "dolku" in d1["open"][0]["why"]
    s = json.loads((tmp_path / "holddip_summary.json").read_text(encoding="utf-8"))
    rules = next(x for x in s["strategies"] if x["key"] == "d1")["rules"]
    assert rules["reentry"] == "dip" and rules["res"] == "15s" and not S(b, "v0")["open"]


def test_holdpart_sells_in_parts(tmp_path):
    b, m = _bot(tmp_path, "--name", "holdpart", "--strategies", "v0,h1,h3", events=[_ev("AAA")])
    m.price["AAA"] = 1.0
    b.step()
    m.price["AAA"] = tp_price(1.0, 0.10, 0.03) * 1.001  # +10%: v0 zamyka, h1 sprzedaje 1/3, h3 czeka na +30%
    b.step()
    assert not S(b, "v0")["open"] and abs(S(b, "h1")["open"][0]["parts_left"] - 2 / 3) < 1e-6 and S(b, "h3")["open"]
    m.price["AAA"] = tp_price(1.0, 0.30, 0.03) * 1.001  # +30%: h3 zamyka calosc, h1 sprzedaje druga 1/3
    b.step()
    assert not S(b, "h3")["open"] and abs(S(b, "h3")["closed"][0]["result"] - 0.30) < 0.01
    assert abs(S(b, "h1")["open"][0]["parts_left"] - 1 / 3) < 1e-6
    m.price["AAA"] = 1.0  # powrot ponizej +10%: h1 sprzedaje reszte (ochrona)
    b.step()
    assert not S(b, "h1")["open"] and S(b, "h1")["closed"][0]["reason"].startswith("ochrona reszty")
