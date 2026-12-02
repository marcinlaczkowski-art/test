"""Bot POPULARNE (papier): wejscie, gdy moneta nowo pojawia sie na liscie Popularne pump.fun; wyjscie jak bot TRZYMA SIE."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.pop_bot import PopBot, board_coins, parser  # noqa: E402

SOL = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
BSC = "eip155:56"


class Alerts:
    def send(self, kind, text, **kw):
        pass


class Market:
    def __init__(self):
        self.price, self.board, self.calls = {}, [], []

    def get(self, url):
        self.calls.append(url)
        if "/coins/boards/trending" in url:
            return {"board": "trending", "coins": [{"mint": m, "chain_id": ch, "symbol": m[:4], "usd_market_cap": 50000,
                                                     "volume_1h_usd": 9000} for m, ch in self.board]}
        mint = url.split("/trades/")[1].split("/")[1].split("?")[0]
        if mint not in self.price:
            return None
        return {"trades": [{"priceUsd": str(self.price[mint]), "blockTimeMs": time.time() * 1000}]}


def _bot(tmp_path, *args):
    m = Market()
    b = PopBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", *args]), get=m.get, alerts=Alerts())
    return b, m


def S(b, key):
    return next(x for x in b.strats if x.key == key).st


def test_board_parsing():
    rows = board_coins({"coins": [{"mint": "A", "chain_id": SOL}, {"mint": "B"}, {"mint": "C", "chain_id": BSC}]}, 30)
    assert [(r, c["mint"]) for r, c in rows] == [(1, "A"), (3, "C")]
    assert board_coins(None, 30) == [] and len(board_coins({"coins": [{"mint": str(i), "chain_id": SOL} for i in range(50)]}, 30)) == 30


def test_first_read_is_baseline_then_buys_new_entries(tmp_path):
    b, m = _bot(tmp_path)
    m.board = [("AAA", SOL), ("BBB", BSC)]
    m.price.update(AAA=1.0, BBB=1.0, CCC=2.0)
    b.step()
    assert not S(b, "v0")["open"]  # punkt odniesienia - nic nie kupujemy
    m.board = [("CCC", BSC), ("AAA", SOL)]
    b.step()
    for k in ("v0", "v1", "v3"):
        assert [(p["mint"], p["chain"]) for p in S(b, k)["open"]] == [("CCC", BSC)]
    assert "Popularne (#1)" in S(b, "v0")["open"][0]["why"]
    s = json.loads((tmp_path / "popbot_summary.json").read_text(encoding="utf-8"))
    assert s["bot"] == "popbot" and s["board"][0]["mint"] == "CCC" and len(s["strategies"]) == 3
    assert not (tmp_path / "holdbot_summary.json").exists()


def test_cooldown_and_reappearance(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0")
    m.board = [("AAA", SOL)]
    m.price.update(AAA=1.0, BBB=1.0)
    b.step()
    m.board = [("AAA", SOL), ("BBB", SOL)]
    b.step()
    m.price["BBB"] = 1.2  # +10% po kosztach -> sprzedaz
    b.step()
    assert len(S(b, "v0")["closed"]) == 1
    m.board = [("AAA", SOL)]  # BBB wypada z listy
    b.step()
    m.board = [("AAA", SOL), ("BBB", SOL)]  # i wraca - w okresie karencji nie kupujemy
    b.step()
    assert not S(b, "v0")["open"]


def test_long_gap_resets_baseline(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0")
    m.board = [("AAA", SOL)]
    m.price.update(AAA=1.0, BBB=1.0)
    b.step()
    b.st["board"]["ts"] -= 3600  # np. restart po godzinie
    m.board = [("AAA", SOL), ("BBB", SOL)]
    b.step()
    assert not S(b, "v0")["open"]


def test_board_read_not_every_cycle(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0")
    b.a.board_every = 60
    m.board = [("AAA", SOL)]
    b.step()
    b.step()
    assert sum("/boards/" in u for u in m.calls) == 1


def test_board_unavailable_keeps_state(tmp_path):
    b, m = _bot(tmp_path, "--strategies", "v0")
    m.board = [("AAA", SOL)]
    b.step()
    m.board = []
    b.step()
    assert b.st["board"]["mints"] == ["AAA"]
