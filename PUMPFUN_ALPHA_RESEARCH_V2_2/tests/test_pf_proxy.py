"""Wspolny posrednik do pump.fun: pamiec, jedno zapytanie dla wielu botow, wspolne tempo, przerwa po 429, ostatnia znana odpowiedz."""
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.pf_proxy import Proxy, cache_key  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def make(codes=None, **kw):
    clk, calls = Clock(), []

    def fetch(path):
        calls.append(path)
        code = (codes or {}).get(len(calls), 200)
        return code, f'{{"n":{len(calls)}}}'.encode()
    return Proxy(fetch=fetch, clock=clk, sleep=clk.sleep, **kw), clk, calls


def test_cache_key_ignores_time():
    assert cache_key("/candles/x/M?res=1m&to=123&limit=60") == cache_key("/candles/x/M?limit=60&res=1m&to=999")


def test_cache_and_ttl():
    px, clk, calls = make()
    assert px.get("/trades/s/M?limit=100") == (200, b'{"n":1}')
    clk.t += 1.0
    assert px.get("/trades/s/M?limit=100")[1] == b'{"n":1}' and len(calls) == 1  # 1,5 s pamieci
    clk.t += 1.0
    assert px.get("/trades/s/M?limit=100")[1] == b'{"n":2}'
    assert px.stats()["hits"] == 1 and px.stats()["upstream"] == 2


def test_rate_limit_and_429_cooldown_with_stale():
    px, clk, calls = make(codes={3: 429}, rate=1.0, burst=2, cooldown_s=20)
    px.get("/coins/boards/graduated?limit=60")
    clk.t += 5
    px.get("/coins/boards/graduated?limit=60")
    clk.t += 5
    code, body = px.get("/coins/boards/graduated?limit=60")  # 429 -> ostatnia znana odpowiedz
    assert code == 200 and body == b'{"n":2}' and px.stats()["r429"] == 1 and px.stats()["stale"] == 1
    code, _ = px.get("/trades/s/NEW?limit=100")  # przerwa po 429 i brak pamieci -> 503 bez czekania
    assert code == 503 and len(calls) == 3
    clk.t += 25
    assert px.get("/trades/s/NEW?limit=100")[0] == 200


def test_concurrent_identical_requests_go_upstream_once():
    gate = threading.Event()
    calls = []

    def fetch(path):
        calls.append(path)
        gate.wait(2)
        return 200, b"{}"
    px = Proxy(fetch=fetch)
    out = []
    ts = [threading.Thread(target=lambda: out.append(px.get("/trades/s/M?limit=100"))) for _ in range(5)]
    for t in ts:
        t.start()
    gate.set()
    for t in ts:
        t.join(5)
    assert len(calls) == 1 and all(o[0] == 200 for o in out) and len(out) == 5
