"""Nowy format listy 'graduated' pump.fun (od 3.12.2026 bez pump_swap_pool / pool_address): pula z transakcji; odpis martwych monet."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.test_grad_bot import SOL, Alerts, Market  # noqa: E402
from tests.test_live_bot import FakeEx, bot  # noqa: E402
from tools.grad_bot import GradBot, PoolCache, parser  # noqa: E402


class NewMarket(Market):
    """Lista bez pol puli; pula tylko w transakcjach (pool.address, venue)."""

    def __init__(self, path, pools):
        super().__init__(path)
        self.pools = pools  # mint -> (adres, venue) albo None

    def get(self, url):
        j = super().get(url)
        if self.board_path in url:
            for c in j["coins"]:
                c.pop("pump_swap_pool", None)
            return j
        mint = url.split("/")[5].split("?")[0]
        if "/trades/" in url and isinstance(j, dict) and self.pools.get(mint):
            addr, venue = self.pools[mint]
            for t in j["trades"]:
                t.update(pool={"address": addr}, venue=venue)
        return j


def test_grad_bot_takes_pool_from_trades(tmp_path):
    m = NewMarket("/coins/boards/graduated", {"NEWpump": ("POOL1", "pump_amm"), "DBC": ("D1", "meteora_damm_v2")})
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--pump-only"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    m.board = [("NEWpump", SOL, 3.0, None, 300), ("DBC", SOL, 3.0, None, 300), ("NOTRADES", SOL, 3.0, None, 300)]
    m.price.update(NEWpump=1.0, DBC=1.0)
    b.step()
    w = {x["mint"]: x for x in b.watch}
    assert set(w) == {"NEWpump", "DBC"} and w["NEWpump"]["pool"] == "POOL1" and w["NEWpump"]["buy"]
    assert w["DBC"]["why_not"][0].startswith("nie pump.fun")
    n = sum("/trades/" in u and "NEWpump" in u for u in m.calls)
    b.next_board = 0
    b.step()
    assert sum("/trades/" in u and "NEWpump" in u and "limit=20" in u for u in m.calls) == 1 and n >= 1  # pula zapamietana


def test_pool_cache_ignores_curve_trades_and_retries_later():
    calls = []

    def get(url):
        calls.append(url)
        return {"trades": [{"blockTimeMs": 900_000, "venue": "pump", "pool": {"address": "CURVE"}}]}
    pc = PoolCache(get)
    c = {"mint": "Xpump", "chain_id": SOL}
    assert pc(c, 1000.0, 2000.0) == (None, None)
    assert pc(c, 1000.0, 2010.0) == (None, None) and len(calls) == 1  # brak - ponowna proba dopiero po 15 s
    assert pc(c, 1000.0, 2020.0) == (None, None) and len(calls) == 2
    assert pc({"mint": "Y", "pump_swap_pool": "P"}, 0, 0) == ("P", "pump_amm")


def test_v3_board_without_pool_fields(tmp_path):
    from tests.test_v3_bot import T0, Clock, Ex, Market as VMarket
    from tools.v3_bot import V3Bot, parser as vparser

    class M(VMarket):
        def get(self, url):
            j = super().get(url)
            if "/boards/graduated" in url:
                j["coins"][0].pop("pump_swap_pool")
            else:
                j["trades"] = [{**t, "pool": {"address": "PX"}} for t in j["trades"]]
            return j
    m, clk = M(), Clock()
    b = V3Bot(tmp_path, vparser().parse_args(["--dir", str(tmp_path)]), get=m.get, executor=Ex(), clock=clk)
    b.board(clk.t)
    assert "AAApump" not in b.coins  # brak transakcji - brak puli
    m.trades = [{"key": "k1", "ts": T0 + 1, "side": "buy", "venue": "pump_amm", "tok": 10, "sol": 0.1, "usd": 10, "px": 1, "trader": "W"}]
    b.next_board = 0
    b.board(clk.t + 20)
    assert b.coins["AAApump"]["pool"] == "PX"


def test_dead_coin_written_off_after_tries(tmp_path):
    ex = FakeEx()
    b, m = bot(tmp_path, ex, "--retry-every-s", "0", "--dead-tries", "3")
    b.step()
    ex.swap = lambda i, o, amount, max_impact=None, check=None: {"ok": False, "error": "za duży wpływ na cenę (100.0%)", "impact": 1.0}
    b.strats[0].close(b.strats[0].st["open"][0], 0.0, "test")
    m.board = []
    for _ in range(4):
        for x in b.lv["retry"]:
            x["next"] = 0
        b.retry_sells()
    lv = b.strats[0].st["closed"][0]["live"]
    assert not b.lv["retry"] and lv["tokens_left"] == 0 and lv["written_off"] and lv["fills"][-1]["side"] == "odpis"
    assert lv["pnl_usd"] == -5.0 and time.time() > 0


def test_pump_coin_without_pump_suffix(tmp_path):
    from tools.hold_bot import PUMP_MINTS
    from tools.live_bot import group

    class PM(NewMarket):
        def get(self, url):
            j = super().get(url)
            if self.board_path in url:
                for c in j["coins"]:
                    c["program"] = "pump" if c["mint"].startswith("Gq") else "meteora_dbc"
            return j
    m = PM("/coins/boards/graduated", {"Gqnq57ae7R": ("POOLQ", "pump_amm"), "DBC2": ("D2", "meteora_damm_v2")})
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--pump-only"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    m.board = [("Gqnq57ae7R", SOL, 3.0, None, 300), ("DBC2", SOL, 3.0, None, 300)]
    m.price.update(Gqnq57ae7R=1.0, DBC2=1.0)
    b.step()
    w = {x["mint"]: x for x in b.watch}
    assert w["Gqnq57ae7R"]["buy"] and w["DBC2"]["why_not"][0].startswith("nie pump.fun")
    assert group("Gqnq57ae7R") == "pump" and group("DBC2") == "inne" and "DBC2" not in PUMP_MINTS


def test_curve_bot_tracks_launch_without_pump_suffix(tmp_path):
    from tests.test_curve_bot import make, run
    b, clock, ex, st = make(tmp_path, launches=[{"mint": "Gqnq57DZ1MDkPpHHJLwLUB1mqR8Y4yn9L5UCsP4ae7R", "ts": 1_000_000.0 - 60, "curve": "CURVE1"}])
    st["real"]["CURVE1"] = 28.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 31.0
    run(b, clock, 6)
    assert b.st["strategies"]["K30"]["open"]


def test_pool_cache_shared_between_bots_of_one_runner():
    calls = []

    def get(url):
        calls.append(url)
        return {"trades": [{"blockTimeMs": 2_000_000, "venue": "pump_amm", "pool": {"address": "P1"}}]}
    c = {"mint": "Zpump", "chain_id": SOL}
    for _ in range(17):  # 17 strategii symulacji realnej - jedno zapytanie
        assert PoolCache.shared(get)(c, 1000.0, 2000.0) == ("P1", "pump_amm")
    assert len(calls) == 1
