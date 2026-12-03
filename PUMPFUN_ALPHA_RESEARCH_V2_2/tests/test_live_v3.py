"""Strategia Bota V3 (BM30) w bocie LIVE: prawdziwe kupno/sprzedaz przez wykonawce, wspolne zabezpieczenia LiveRunner,
ponawianie sprzedazy, odpis martwej monety, tryb na sucho = symulacja Bota V3."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.test_v3_bot import T0, Clock, Ex, Market, tr  # noqa: E402
from tools import live_profiles as LP  # noqa: E402
from tools.live_bot import LiveRunner, parser as live_parser  # noqa: E402
from tools.live_v3 import LiveV3Bot  # noqa: E402


class LiveEx(Ex):
    live, pubkey, why_dry = True, "WALLET", None

    def __init__(self):
        super().__init__()
        self.swaps, self.sell_fail = [], 0
        self.sell_impact = 0.01

    def swap(self, i, o, amount, max_impact=None, check=None):
        q = self.quote(i, o, amount)
        if check and check(q):
            return {"ok": False, "error": check(q)}
        self.swaps.append((i, o, amount))
        if i.startswith("So1"):
            return {"ok": True, "sig": f"B{len(self.swaps)}", "out_amount": int(q["outAmount"]), "sol_spent": amount + 5000, "impact": 0.005}
        if self.sell_fail:
            self.sell_fail -= 1
            return {"ok": False, "error": "za duży wpływ na cenę", "impact": self.sell_impact}
        return {"ok": True, "sig": f"S{len(self.swaps)}", "sol_received": int(q["outAmount"]) - 5000, "tokens_sold": amount, "impact": 0.01}

    def status(self, sig, history=True):
        return "ok"

    def token_balance(self, mint):
        return None

    def close_empty(self, mint):
        return 2_000_000

    def sol_balance(self):
        return 10 ** 9


class Runner:
    def __init__(self, block=None):
        self.block, self.cfg, self.st = block, {"max_impact": 0.10}, {"buys": []}

    def buy_block(self, b):
        return self.block

    def bot_name(self, pid):
        return "livepart-" + pid.replace(":", "-")


def live_bot(tmp_path, ex=None, block=None):
    a = live_parser().parse_args(["--dir", str(tmp_path)])
    a.pump_only = True
    clk, m, ex = Clock(), Market(), ex or LiveEx()
    r = Runner(block)
    b = LiveV3Bot(tmp_path, a, get=m.get, executor=ex, runner=r, profile="v3:BM30", key="BM30", clock=clk)
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1.0 + i / 20) for i in range(20)]
    return b, clk, m, ex, r


def test_live_buy_only_selected_strategy_and_real_amounts(tmp_path):
    b, clk, m, ex, r = live_bot(tmp_path)
    clk.t = T0 + 31
    b.step()
    s = b.st["strategies"]
    assert list(s) == ["BM30"] and len(s["BM30"]["open"]) == 1
    p = s["BM30"]["open"][0]
    assert p["live"]["mode"] == "NA ŻYWO" and p["live"]["sol_in"] == 50_005_000 and p["live"]["fills"][0]["sig"] == "B1"
    assert len(ex.swaps) == 1 and len(r.st["buys"]) == 1
    assert (tmp_path / "livepart-v3-BM30_state.json").exists() and not (tmp_path / "wallet_memory.json").exists()


def test_live_blocked_by_runner_guard(tmp_path):
    b, clk, m, ex, r = live_bot(tmp_path, block="bot zatrzymany (STOP na stronie)")
    clk.t = T0 + 31
    b.step()
    assert not b.st["strategies"]["BM30"]["open"] and not ex.swaps and b.lv["blocked"] == 1


def test_live_sell_retry_then_close_with_refund(tmp_path):
    b, clk, m, ex, r = live_bot(tmp_path)
    clk.t = T0 + 31
    b.step()
    s = b.st["strategies"]["BM30"]
    ex.sell_fail = 1
    clk.t = T0 + 31 + 1800  # limit 30 min - sprzedaz calosci
    b.step()
    assert s["open"] and b.lv["retry"] and b.lv["failed"][0]["side"] == "sprzedaż"
    clk.t += 60
    b.step()
    assert not s["open"] and s["closed"][0]["reason"] == "limit czasu 30 min"
    lv = s["closed"][0]["live"]
    assert lv["tokens_left"] == 0 and lv["refund"] == 2_000_000 and lv["pnl_sol"] == lv["sol_out"] + 2_000_000 - lv["sol_in"]


def test_live_dead_coin_written_off(tmp_path):
    ex = LiveEx()
    b, clk, m, ex, r = live_bot(tmp_path, ex)
    b.a.dead_tries = 2
    clk.t = T0 + 31
    b.step()
    s = b.st["strategies"]["BM30"]
    ex.sell_fail, ex.sell_impact = 10, 0.9
    for i in range(4):
        clk.t = T0 + 31 + 1800 + i * 200
        b.step()
    assert not s["open"] and s["closed"][0]["live"].get("written_off") and "odpis" in s["closed"][0]["reason"]


def test_dry_mode_is_v3_simulation(tmp_path):
    ex = Ex()
    ex.live = False
    b, clk, m, ex, r = live_bot(tmp_path, ex)
    clk.t = T0 + 31
    b.step()
    assert not b.st["strategies"]["BM30"]["open"] and b.queue  # symulacja: opoznienie wykonania jak w Bocie V3
    clk.t = T0 + 34
    b.step()
    p = b.st["strategies"]["BM30"]["open"][0]
    assert p["live"]["mode"] == "NA SUCHO" and len(r.st["buys"]) == 1


def test_runner_creates_v3_profile(tmp_path):
    m = Market()
    a = live_parser().parse_args(["--dir", str(tmp_path), "--board-every", "0"])
    LP.save(tmp_path, {**LP.DEFAULT, "pump_only": True}, 20)
    ex = LiveEx()
    r = LiveRunner(tmp_path, a, get=m.get, executor=ex)
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1.0 + i / 20) for i in range(20)]
    import tools.live_v3 as LV
    r.bot("v3:BM30").clock = lambda: T0 + 31
    assert isinstance(r.bots["v3:BM30"], LV.LiveV3Bot)
    r.step()
    assert r.open_count() == 1
    s = json.loads((tmp_path / "livepart_summary.json").read_text(encoding="utf-8"))
    row = next(x for x in s["strategies"] if x["key"] == "v3:BM30")
    assert row["active"] and len(row["open"]) == 1 and "limit 30 min" in row["name"]
