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
    m.price["OLDUP"] = 1.15 * 0.85  # stop-loss -12%
    b.step()
    s = next(s for s in b.strats if s.key == "w1")
    assert not s.st["open"] and s.st["closed"][0]["reason"].startswith("stop-loss")
    summ = json.loads((tmp_path / "maturebot_summary.json").read_text(encoding="utf-8"))
    assert "wybicie" in summ["entry_rule"] and {x["key"] for x in summ["strategies"]} == {"w1", "w2"}
