"""TRZYMA SIE: prawdziwe swiece 15 min (pump.fun v3) 5 wzorcowych tokenow (geeg, zielone kolko, SLOP, QUOTIENT i ICE z Elysium)
i 4 pump&dumpow z graduacji pump.fun (29.11-1.12.2026)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.holding import assess, holding_signal, slots_from_candles, swings  # noqa: E402
from tools.radar import ELY_CHAIN, Radar, abi_string, parser  # noqa: E402

CASES = json.loads((Path(__file__).parent / "fixtures" / "holding_cases.json").read_text())


def first_signal_hours(case):
    """Kiedy (godziny od wybicia) test wytrzymalosci pierwszy raz daje sygnal - sprawdzany co 15 min, jak w radarze."""
    end = case["candles"][-1]["openTimeMs"] // 1000 + 900
    s = slots_from_candles(case["candles"], end, case["supply"])
    mc_known = bool(case["supply"])
    k0 = next((k for k, r in enumerate(s) if r[4] >= 30000), None) if mc_known else 0
    if k0 is None:
        return None
    for k in range(k0 + 24, len(s)):
        f = assess(s[:k + 1], mc_known)
        if f and f["holding"]:
            return (k - k0) / 4
    return None


def test_reference_tokens_are_detected():
    hours = {c["name"]: first_signal_hours(c) for c in CASES.values() if c["name"] != "dump"}
    assert hours["geeg"] is not None and hours["geeg"] <= 8
    assert hours["zielone kolko"] is not None and hours["zielone kolko"] <= 8
    assert hours["SLOP"] is not None
    assert hours["QUOTIENT (Elysium)"] is not None and hours["ICE (Elysium)"] is not None


def test_pump_and_dumps_are_not_flagged():
    dumps = [c for c in CASES.values() if c["name"] == "dump"]
    assert len(dumps) == 4
    assert all(first_signal_hours(c) is None for c in dumps)


def test_not_before_six_hours_and_reasons():
    geeg = next(c for c in CASES.values() if c["name"] == "geeg")
    end = geeg["candles"][-1]["openTimeMs"] // 1000 + 900
    s = slots_from_candles(geeg["candles"], end, geeg["supply"])
    k0 = next(k for k, r in enumerate(s) if r[4] >= 30000)
    f = assess(s[:k0 + 8], True)  # 2 h po wybiciu
    assert not f["holding"] and any("od wybicia" in w for w in f["why_not"])


def test_swings_and_signal():
    assert swings([100, 80, 110, 85, 120]) == 2 and swings([100, 120, 140]) == 0
    f = {"current": 50, "active2h": 1.0, "low6h": 40, "high6h": 80, "retain": 0.5, "vol_h": 20000}
    assert holding_signal(f, 52)[0] == "grn"
    assert holding_signal({**f, "current": 25}, 52)[0] == "red"
    assert holding_signal({**f, "vol_h": 1000}, 52)[0] == "yel"


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.health = routes, {}

    def get(self, src, url, gap):
        for k, v in self.routes.items():
            if k in url:
                return v
        return None


class FakeAlerts:
    def __init__(self):
        self.sent, self.recent = [], []

    def send(self, kind, text, **kw):
        self.sent.append((kind, text))


def test_radar_elysium_feed_and_hold_event(tmp_path, monkeypatch):
    ice_addr = "0x49c08C6Bb912f512A467a2973FB93Cb2c91436dE"
    ice = CASES[ice_addr]
    end = ice["candles"][-1]["openTimeMs"] / 1000 + 600
    monkeypatch.setattr("tools.radar.time.time", lambda: end)  # zegar = koniec danych z fixtury
    lower = ice_addr.lower()
    logs = [{"blockNumber": hex(500), "timeStamp": hex(ice["candles"][-1]["openTimeMs"] // 1000),
             "topics": ["0xtopic", "0x" + "0" * 64, "0x" + "0" * 24 + lower[2:]]}]
    routes = {"getblocknobytime": {"result": {"blockNumber": "100"}}, "getLogs": {"result": logs},
              f"/candles/{ELY_CHAIN}/{lower}": {"candles": ice["candles"]}}
    a = parser().parse_args(["--dir", str(tmp_path)])
    r = Radar(tmp_path, a, http=FakeHttp(routes), alerts=FakeAlerts())
    r.feed_elysium()
    assert lower in r.st["hold"]
    r.check_holding(5)
    kinds = [e["type"] for e in r.st["events"]]
    assert "TRZYMA SIĘ" in kinds and r.st["ely_block"] == 501
    e = next(x for x in r.st["events"] if x["type"] == "TRZYMA SIĘ")
    assert e["unit"] == "cena" and e["range6h"][0] <= e["mc0"] <= e["range6h"][1]
    r.check_holding(5)  # ten sam token w ciagu 12 h - bez drugiego alertu
    assert sum(k == "TRZYMA SIĘ" for k, _ in r.alerts.sent) == 1
    r.save()
    assert json.loads((tmp_path / "radar_summary.json").read_text())["holding_watch"]


def test_abi_string():
    ice = "0x" + "0" * 62 + "20" + "0" * 63 + "3" + "494345" + "0" * 58
    assert abi_string(ice) == "ICE" and abi_string(None) is None and abi_string("0x") is None


def test_old_big_tokens_without_visible_takeoff_are_skipped():
    """Token, ktory od poczatku danych ma MC >= 30k (np. stary, duzy memecoin), to nie wzorzec TRZYMA SIE."""
    candles = [{"openTimeMs": (1_000_000 + 900 * i) * 1000, "open": 5e-4, "high": 5.2e-4, "low": 4.9e-4, "close": 5e-4 * (1 + 0.2 * (i % 3 == 0)),
                "volumeUsd": 20000} for i in range(60)]
    s = slots_from_candles(candles, 1_000_000 + 900 * 60, 1e9)
    assert assess(s, True) is None
