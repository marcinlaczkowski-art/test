"""Wspolna lista sygnalow: jeden odczyt listy po migracji (hub), kopie botow decyduja na tym samym odczycie."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.test_grad_bot import DOWN, SOL, Alerts, Market, S  # noqa: E402
from tools.grad_bot import GradBot, parser as grad_parser  # noqa: E402
from tools.signal_hub import HUB_FILE, SignalHub, parser  # noqa: E402


def test_hub_snapshot_and_bots_decide_on_same_read(tmp_path):
    m = Market("/coins/boards/graduated")
    m.board = [("NEW", SOL, 3.0, "POOL1", 300), ("OLD", SOL, 25.0, "POOL2", 300), ("EVM", "eip155:56", 2.0, "X", 300),
               ("FALL", SOL, 4.0, "POOL4", 300)]
    m.shape["FALL"] = DOWN
    m.price.update(NEW=1.0, FALL=1.0)
    hub = SignalHub(tmp_path, parser().parse_args(["--dir", str(tmp_path)]), get=m.get, alerts=Alerts())
    hub.trend_ttl = 0
    snap = hub.snapshot()
    assert [r["coin"]["mint"] for r in snap["rows"]] == ["NEW", "FALL"] and snap["rows"][0]["pool"] == "POOL1" and snap["rows"][0]["bars"]
    hf = str(tmp_path / HUB_FILE)
    c = Market("/coins/boards/graduated")  # boty nie czytaja listy same
    c.price.update(NEW=1.0, FALL=1.0)
    for n in ("a", "b"):
        (tmp_path / n).mkdir()
    bots = [GradBot(tmp_path / n, grad_parser().parse_args(["--dir", str(tmp_path / n), "--hub-file", hf, *extra]), get=c.get, alerts=Alerts())
            for n, extra in (("a", []), ("b", ["--max-grad-min", "2"]))]
    for b in bots:
        b.step()
    assert [p["mint"] for p in S(bots[0], "v0")["open"]] == ["NEW"]
    assert not S(bots[1], "v0")["open"]  # wlasny filtr kopii (do 2 min po migracji) na tym samym odczycie
    assert not any("/coins/boards/graduated" in u or "/candles/" in u for u in c.calls)
    t_a = S(bots[0], "v0")["open"][0]["entry_ts"]
    bots[0].step()  # ten sam odczyt - bez nowych sygnalow
    assert len(S(bots[0], "v0")["open"]) == 1 and S(bots[0], "v0")["open"][0]["entry_ts"] == t_a


def test_stale_hub_ignored(tmp_path):
    (tmp_path / HUB_FILE).write_text(json.dumps({"seq": "1", "ts": time.time() - 600, "rows": []}))
    b = GradBot(tmp_path, grad_parser().parse_args(["--dir", str(tmp_path), "--hub-file", str(tmp_path / HUB_FILE)]),
                get=Market("/x").get, alerts=Alerts())
    assert b.new_signals() == []
