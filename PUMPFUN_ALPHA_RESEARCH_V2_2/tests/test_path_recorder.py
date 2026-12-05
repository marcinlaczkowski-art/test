"""Zapis przebiegow: decyzje botow z podsumowan, ceny wykonania z limitem zapytan, paczka dzienna; drugi zapis tasmy migracji."""
import gzip
import json
import sys
import tarfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.live_profiles import PROFILES  # noqa: E402
from tools.path_recorder import PathRecorder, parser  # noqa: E402

T0 = 1_796_256_000.0  # 3.12.2026 00:00 UTC (pelna doba)


class Clock:
    def __init__(self, t=T0 + 3600):
        self.t = t

    def __call__(self):
        return self.t


class Ex:
    def __init__(self):
        self.calls = 0

    def sol_usd(self):
        return 100.0

    def quote(self, i, o, amount):
        self.calls += 1
        return {"outAmount": str(amount * 2 if o != "So11111111111111111111111111111111111111112" else amount // 3), "priceImpactPct": "0.01",
                "routePlan": [{"swapInfo": {"label": "Pump.fun Amm"}}]}


def summary(tmp_path, bot, watch, open_=(), closed=()):
    (tmp_path / f"{bot}_summary.json").write_text(json.dumps({"watch": watch, "strategies": [{"key": "gradpartf:p1", "open": list(open_),
                                                                                             "closed": list(closed)}]}))


def rows(tmp_path, name):
    return [json.loads(x) for p in (tmp_path / "research" / "paths").rglob(name) for x in p.read_text(encoding="utf-8").splitlines()]


def test_decisions_and_quotes(tmp_path):
    clk, ex = Clock(), Ex()
    w = {"mint": "Apump", "chain": "solana:x", "symbol": "A", "buy": False, "why_not": ["za mało posiadaczy"], "grad_min": 1.0}
    summary(tmp_path, "realpaper2", [w])
    r = PathRecorder(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--quote-rps", "1"]), executor=ex, clock=clk)
    r.step()
    r.step()  # bez zmiany - bez nowego zdarzenia
    assert [x["kind"] for x in rows(tmp_path, "decisions.jsonl")] == ["eval"]
    pos = {"mint": "Apump", "chain": "solana:x", "symbol": "A", "entry_ts": int(clk.t), "entry": 1.0, "why": "test", "live": {"group": "pump"}}
    summary(tmp_path, "realpaper2", [{**w, "buy": True, "why_not": []}], open_=[pos])
    clk.t += 10
    r.step()
    summary(tmp_path, "realpaper2", [], closed=[{**pos, "exit_ts": int(clk.t), "result": 0.5, "reason": "cel", "live": {"pnl_usd": 2.5, "group": "pump"}}])
    clk.t += 10
    r.step()
    r.step()
    kinds = [x["kind"] for x in rows(tmp_path, "decisions.jsonl")]
    assert kinds == ["eval", "eval", "entry", "exit"]
    q = rows(tmp_path, "quotes.jsonl")
    assert q and q[0]["tokens"] and q[0]["sol_out"] == q[0]["tokens"] // 3 and q[0]["route"] == "Pump.fun Amm"
    n = len(q)
    clk.t += 30  # < 60 s od ostatniej wyceny - bez nowej
    r.step()
    assert len(rows(tmp_path, "quotes.jsonl")) == n
    clk.t += 7200 + 700  # po --follow-s moneta wypada ze sledzenia
    r.step()
    assert "Apump" not in r.st["tracked"]


def test_quote_budget(tmp_path):
    clk, ex = Clock(), Ex()
    summary(tmp_path, "v3sim", [{"mint": f"M{i}pump", "chain": "solana:x", "buy": False, "why_not": ["x"]} for i in range(20)])
    r = PathRecorder(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--quote-rps", "0.3"]), executor=ex, clock=clk)
    r.step()
    assert ex.calls == 0  # budzet startuje od zera
    for _ in range(10):
        clk.t += 10
        r.step()
    assert 0 < ex.calls <= 0.3 * 100 + 4  # najwyzej --quote-rps zapytan/s


def test_daily_pack(tmp_path):
    clk = Clock(T0 + 86400 + 4 * 3600)  # 4.12 04:00 UTC -> paczka 3.12
    d0 = time.strftime("%Y-%m-%d", time.gmtime(T0))
    for sub in ("research/paths", "research/migrations", "research/migrations_late", "ticks"):
        p = tmp_path / sub / d0
        p.mkdir(parents=True)
        (p / "x.txt").write_text("1")
    r = PathRecorder(tmp_path, parser().parse_args(["--dir", str(tmp_path)]), executor=Ex(), clock=clk)
    r.step()
    f = tmp_path / "export" / f"{d0}.tar.gz"
    names = tarfile.open(f).getnames()
    assert {f"paths/{d0}/x.txt", f"migrations/{d0}/x.txt", f"migrations_late/{d0}/x.txt", f"ticks/{d0}/x.txt"} <= set(names)
    idx = json.loads((tmp_path / "export" / "index.json").read_text())
    assert idx["files"][0]["day"] == d0
    m = f.stat().st_mtime
    r.step()  # drugi raz bez nowej paczki
    assert f.stat().st_mtime == m


def test_recorder_late_tape(tmp_path):
    from tools.recorder import Recorder, parser as rparser
    clk = Clock(T0)
    calls = []

    def get(url):
        if "/boards/graduated" in url:
            return {"coins": [{"mint": "Mpump", "chain_id": "solana:x", "graduated_timestamp": T0 * 1000, "symbol": "M"}]}
        calls.append(url)
        return {"trades": [{"blockTimeMs": (clk.t - 10) * 1000, "side": "buy", "venue": "pump_amm", "trader": {"address": "W"}, "txId": "t"}],
                "cursor": None}
    r = Recorder(tmp_path, rparser().parse_args(["--dir", str(tmp_path)]), get=get, clock=clk)
    r.step()
    assert {x["kind"] for x in r.idx["pending"]} == {"migration", "migration_late"}
    clk.t = T0 + 3700
    r.step()
    assert not list((tmp_path / "research" / "migrations_late").rglob("*.gz"))
    clk.t = T0 + 9100
    r.step()
    f = list((tmp_path / "research" / "migrations_late").rglob("Mpump.json.gz"))[0]
    assert json.load(gzip.open(f, "rt", encoding="utf-8"))["trades"][0]["trader"] == "W"


def test_gradpartf20_profile():
    p = PROFILES["gradpartf20:p1"]
    assert abs(p["args"]["max_hold_h"] - 1 / 3) < 1e-9 and p["args"]["min_mc"] == PROFILES["gradpartf:p1"]["args"]["min_mc"]


def test_jupiter_key_switches_to_paid_api(monkeypatch):
    import urllib.request
    from types import SimpleNamespace
    from tools.live_exec import Executor
    seen = {}

    class Resp:
        def read(self):
            return b"{}"

    def fake(req, timeout=20):
        seen["url"], seen["key"] = req.full_url, req.headers.get("X-api-key")
        return Resp()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    ex = Executor(SimpleNamespace())
    monkeypatch.delenv("JUP_API_KEY", raising=False)
    ex.http_json("https://lite-api.jup.ag/swap/v1/quote?x=1")
    assert seen == {"url": "https://lite-api.jup.ag/swap/v1/quote?x=1", "key": None}
    monkeypatch.setenv("JUP_API_KEY", "k123")
    ex.http_json("https://lite-api.jup.ag/swap/v1/quote?x=1")
    assert seen == {"url": "https://api.jup.ag/swap/v1/quote?x=1", "key": "k123"}
    ex.http_json("https://example.com/rpc", {"a": 1})
    assert seen["key"] is None
    a = parser().parse_args([])
    assert a.quote_rps == 4 and a.quote_every_s == 10


def test_rate_limit_slows_down_and_v3_retries_sell(tmp_path):
    clk = Clock()

    class Limited(Ex):
        transient = True

        def quote(self, i, o, amount):
            self.calls += 1
            return None
    ex = Limited()
    summary(tmp_path, "v3sim", [{"mint": f"M{i}pump", "chain": "solana:x", "buy": False, "why_not": ["x"]} for i in range(20)])
    r = PathRecorder(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--quote-rps", "5"]), executor=ex, clock=clk)
    for _ in range(5):
        clk.t += 10
        r.step()
    assert r.rate < 1 and r.stats["limited"] > 0 and not rows(tmp_path, "quotes.jsonl")  # odmowy nie zapisywane jako wyceny
    from tools.v3_bot import V3Bot, parser as vparser
    b = V3Bot(tmp_path, vparser().parse_args(["--dir", str(tmp_path)]), get=lambda u: {}, executor=ex, clock=clk)
    s = b.st["strategies"]["BR"]
    p = {"mint": "Xpump", "live": {"tokens_left": 100, "sol_out": 0, "fills": []}}
    s["open"].append(p)
    q = {"due": clk.t, "kind": "sell", "strat": s, "pos": p, "mint": "Xpump", "amount": 100, "reason": "test", "emergency": False}
    b.do_sell(q, clk.t)
    assert p in s["open"] and b.queue and b.queue[0]["tries"] == 1  # limit - ponowienie, nie sprzedaz za 0


def test_recorder_nofeed_and_failing_tape_does_not_block(tmp_path):
    from tools.recorder import Recorder, parser as rparser
    clk = Clock(T0)
    calls = []

    def get(url):
        if "/boards/graduated" in url:
            return {"coins": [{"mint": m, "chain_id": "solana:x", "graduated_timestamp": T0 * 1000, "symbol": m} for m in ("Mbad", "Mok")]}
        calls.append(url)
        if "Mbad" in url:
            raise RuntimeError("boom")
        return {"trades": [{"blockTimeMs": (clk.t - 10) * 1000, "side": "buy", "trader": {"address": "W"}, "txId": "t"}], "cursor": None}
    a = rparser().parse_args(["--dir", str(tmp_path), "--late-delay-s", "0"])
    r = Recorder(tmp_path, a, get=get, clock=clk)
    r.step()
    clk.t = T0 + 3700
    r.step()
    assert all("_nofeed=1" in u for u in calls)
    assert list((tmp_path / "research" / "migrations").rglob("Mok.json.gz"))
    assert [x["key"] for x in r.idx["pending"]] == ["m:Mbad"] and r.idx["pending"][0]["retry"] == 1
    # stan zapisany mimo bledu - po restarcie nic nie ginie
    assert Recorder(tmp_path, a, get=get, clock=clk).idx["seen"].keys() >= {"m:Mbad", "m:Mok"}
