"""Bot TRZYMA SIE (papier): wejscie z sygnalu radaru, wyjscie przy +10% po kosztach, trzymanie przy spadku."""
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


class Market:
    """Falszywe API pump.fun: cena ustawiana w tescie."""
    def __init__(self):
        self.price = {}

    def get(self, url):
        mint = url.split("/trades/")[1].split("/")[1].split("?")[0]
        if mint not in self.price:
            return None
        return {"trades": [{"priceUsd": str(self.price[mint]), "blockTimeMs": time.time() * 1000}]}


def _bot(tmp_path, *args, events=()):
    (tmp_path / "radar_summary.json").write_text(json.dumps({"events": list(events)}))
    m = Market()
    b = HoldBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), *args]), get=m.get, alerts=Alerts())
    return b, m


def _ev(mint, typ="TRZYMA SIĘ", age=60, chain="solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"):
    return {"type": typ, "mint": mint, "ts": int(time.time() - age), "chain": chain, "symbol": mint[:4], "reason": "test"}


def test_math():
    assert abs(net_return(1.0, 1.0, 0.03) - (0.97 / 1.03 - 1)) < 1e-12
    t = tp_price(1.0, 0.10, 0.03)
    assert abs(net_return(1.0, t, 0.03) - 0.10) < 1e-12 and 1.16 < t < 1.17  # +10% po kosztach = ok. +16,8% ceny


def test_enters_only_hold_signals_once(tmp_path):
    b, m = _bot(tmp_path, events=[_ev("AAA"), _ev("BBB", typ="SKOK 5 MIN"), _ev("OLD", age=7200)])
    m.price.update(AAA=1.0, BBB=1.0, OLD=1.0)
    b.step()
    assert [p["mint"] for p in b.st["open"]] == ["AAA"]
    b.step()  # ten sam sygnal drugi raz - bez nowej pozycji
    assert len(b.st["open"]) == 1


def test_takes_profit_after_costs_and_holds_on_drop(tmp_path):
    b, m = _bot(tmp_path, events=[_ev("AAA"), _ev("CCC")])
    m.price.update(AAA=1.0, CCC=1.0)
    b.step()
    m.price.update(AAA=1.12, CCC=0.40)  # +12% ceny to jeszcze strata po kosztach; -60% - trzymamy
    b.step()
    assert {p["mint"] for p in b.st["open"]} == {"AAA", "CCC"} and not b.st["closed"]
    m.price["AAA"] = 1.17  # > +16,8% ceny = +10% po kosztach
    b.step()
    assert [c["mint"] for c in b.st["closed"]] == ["AAA"] and b.st["closed"][0]["result"] >= 0.10
    ccc = b.st["open"][0]
    assert ccc["mint"] == "CCC" and ccc["unreal"] < -0.6 and ccc["min"] == 0.40
    m.price["CCC"] = 1.2  # odrobil - sprzedaz
    b.step()
    assert not b.st["open"] and len(b.st["closed"]) == 2
    s = json.loads((tmp_path / "holdbot_summary.json").read_text())
    assert s["mode"] == "PAPIER" and s["stats"]["closed"] == 2 and s["stats"]["win_rate"] == 1.0 and s["rules"]["stop_loss"] is None


def test_reentry_after_pullback(tmp_path):
    b, m = _bot(tmp_path, "--reentry-drop", "0.1", events=[_ev("AAA")])
    m.price["AAA"] = 1.0
    b.step()
    m.price["AAA"] = 1.2
    b.step()
    assert not b.st["open"]
    m.price["AAA"] = 1.1  # tylko -8% od wyjscia
    b.step()
    assert not b.st["open"]
    m.price["AAA"] = 1.05  # -12,5% od wyjscia -> ponowne wejscie
    b.step()
    assert b.st["open"] and b.st["open"][0]["reentry"]


def test_no_price_no_entry_and_stats(tmp_path):
    b, m = _bot(tmp_path, events=[_ev("NOPRICE")])
    b.step()
    assert not b.st["open"]
    st = stats([{"result": 0.1, "entry_ts": 0, "exit_ts": 3600}], [{"unreal": -0.5}], 10)
    assert st["realized_usd"] == 1.0 and st["unrealized_usd"] == -5.0 and st["equity_usd"] == -4.0 and st["open_underwater"] == 1
