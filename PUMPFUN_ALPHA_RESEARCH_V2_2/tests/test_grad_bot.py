"""Bot SWIEZE PUMPSWAP (papier) i strategie z potwierdzeniem wejscia (popsafe)."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.grad_bot import GradBot, momentum, parser  # noqa: E402
from tools.pop_bot import PopBot, parser as pop_parser  # noqa: E402

SOL = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
UP = [1.02 ** i for i in range(40)]
DOWN = [2 * 0.98 ** i for i in range(40)]


def candles(prices, step=60):
    t0 = int(time.time()) - len(prices) * step
    return [{"openTimeMs": (t0 + i * step) * 1000, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "volumeUsd": 500}
            for i, p in enumerate(prices)]


class Alerts:
    def send(self, *a, **k):
        pass


class Market:
    def __init__(self, board_path):
        self.board_path, self.board, self.shape, self.price, self.calls = board_path, [], {}, {}, []

    def get(self, url):
        self.calls.append(url)
        if self.board_path in url:
            now = time.time()
            return {"coins": [{"mint": m, "chain_id": ch, "symbol": m[:4], "created_timestamp": (now - 1800) * 1000,
                               "graduated_timestamp": (now - gmin * 60) * 1000, "pump_swap_pool": pool, "complete": True,
                               "usd_market_cap": 80000, "volume_1h_usd": 20000, "canonical_pool_liquidity_usd": 30000,
                               "holder_count": holders, "top10_share_bps": 2500, "security_verdict": {"verdict": "allow"}}
                              for m, ch, gmin, pool, holders in self.board]}
        mint = url.split("/")[5].split("?")[0]
        if "/candles/" in url:
            return {"candles": candles(self.shape.get(mint, UP))}
        if mint not in self.price:
            return None
        return {"trades": [{"priceUsd": str(self.price[mint]), "blockTimeMs": time.time() * 1000}]}


def S(b, key):
    return next(x for x in b.strats if x.key == key).st


def test_momentum():
    assert momentum([(0, 0, 0, 1.0, 0), (0, 0, 0, 1.1, 0), (0, 0, 0, 1.2, 0), (0, 0, 0, 1.3, 0)], 3) > 0.29
    assert momentum([(0, 0, 0, 1.0, 0)], 3) is None


def test_grad_bot_buys_only_fresh_solana_pumpswap(tmp_path):
    m = Market("/coins/boards/graduated")
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    m.board = [("NEW", SOL, 3.0, "POOL1", 300), ("OLD", SOL, 25.0, "POOL2", 300), ("EVM", "eip155:56", 2.0, "X", 300),
               ("NOPOOL", SOL, 2.0, None, 300), ("JUNK", SOL, 2.0, "POOL3", 1), ("FALL", SOL, 4.0, "POOL4", 300)]
    m.shape["FALL"] = DOWN
    m.price.update(NEW=1.0, OLD=1.0, EVM=1.0, NOPOOL=1.0, JUNK=1.0, FALL=1.0)
    b.step()
    for k in ("v0", "v3"):
        assert [p["mint"] for p in S(b, k)["open"]] == ["NEW"]
    s = json.loads((tmp_path / "gradbot_summary.json").read_text(encoding="utf-8"))
    w = {x["mint"]: x for x in s["watch"]}
    assert set(w) == {"NEW", "JUNK", "FALL"} and w["NEW"]["pool"] == "POOL1" and w["NEW"]["grad_min"] == 3.0
    assert w["FALL"]["why_not"][0].startswith("cena nie rośnie") and any("posiadaczy" in x for x in w["JUNK"]["why_not"])
    assert s["strategies"][0]["rules"]["max_hold_h"] == 0.25 and b.a.use_stream and b.a.interval == 1.0


def test_grad_bot_sells_after_time_limit(tmp_path):
    m = Market("/coins/boards/graduated")
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--max-hold-h", "0.0001",
                                               "--strategies", "v0"]), get=m.get, alerts=Alerts())
    m.board = [("NEW", SOL, 3.0, "POOL1", 300)]
    m.price["NEW"] = 1.0
    b.step()
    time.sleep(0.5)
    m.board, m.price["NEW"] = [], 0.9
    b.step()
    assert not S(b, "v0")["open"] and S(b, "v0")["closed"][0]["reason"] == "limit czasu"


def test_confirmation_buys_only_if_price_holds(tmp_path):
    m = Market("/coins/boards/trending")
    b = PopBot(tmp_path, pop_parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--name", "popsafe", "--res", "1m",
                                                  "--strategies", "v0,c0"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    c0 = next(x for x in b.strats if x.key == "c0")
    c0.confirm_s = 0.3
    m.shape.update(HOLD=[1.05 ** i for i in range(40)], DROP=[1.05 ** i for i in range(40)])
    m.board = []
    now = time.time()
    m.get_orig = m.get

    def get(url):  # lista Popularne z mlodymi monetami
        if "/coins/boards/trending" in url:
            return {"coins": [{"mint": x, "chain_id": SOL, "symbol": x, "created_timestamp": (now - 3600) * 1000, "usd_market_cap": 80000,
                               "volume_1h_usd": 20000, "canonical_pool_liquidity_usd": 30000, "holder_count": 400,
                               "top10_share_bps": 2500, "security_verdict": {"verdict": "allow"}} for x in ("HOLD", "DROP")]}
        return m.get_orig(url)
    b.get = get
    m.price.update(HOLD=1.0, DROP=1.0)
    b.step()
    assert len(S(b, "v0")["open"]) == 2 and not S(b, "c0")["open"] and set(S(b, "c0")["pending"]) == {"HOLD", "DROP"}
    time.sleep(0.4)
    b.a.board_every = 3600  # bez nowych sygnalow
    m.price.update(HOLD=1.02, DROP=0.95)
    b.step()
    st = S(b, "c0")
    assert [p["mint"] for p in st["open"]] == ["HOLD"] and st["skipped"] == 1 and not st["pending"]
    assert "potwierdzone" in st["open"][0]["why"]
    s = json.loads((tmp_path / "popsafe_summary.json").read_text(encoding="utf-8"))
    c = next(x for x in s["strategies"] if x["key"] == "c0")
    assert c["rules"]["confirm_s"] == 0.3 and c["stats"]["skipped"] == 1


def test_stop_loss_strategy_sells_at_minus_30(tmp_path):
    m = Market("/coins/boards/trending")
    b = PopBot(tmp_path, pop_parser().parse_args(["--dir", str(tmp_path), "--board-every", "3600", "--name", "popstop",
                                                  "--strategies", "v0,s0"]), get=m.get, alerts=Alerts())
    for s in b.strats:
        s.enter("AAA", SOL, "AAA", "test")
    m.price["AAA"] = 1.0
    b.cache = {}
    for s in b.strats:
        s.enter("AAA", SOL, "AAA", "test")
    m.price["AAA"] = 0.75  # -25%: oba trzymaja
    b.step()
    assert S(b, "v0")["open"] and S(b, "s0")["open"]
    m.price["AAA"] = 0.69  # -31%: s0 sprzedaje, v0 trzyma
    b.step()
    s0 = S(b, "s0")
    assert S(b, "v0")["open"] and not s0["open"] and s0["closed"][0]["reason"] == "stop-loss -30%"
    s = json.loads((tmp_path / "popstop_summary.json").read_text(encoding="utf-8"))
    assert next(x for x in s["strategies"] if x["key"] == "s0")["rules"]["stop_loss"] == 0.3
    assert next(x for x in s["strategies"] if x["key"] == "v0")["rules"]["stop_loss"] is None


def test_mover_bot_reads_movers_list(tmp_path):
    from tools.mover_bot import MoverBot, parser as mover_parser
    m = Market("/coins/boards/movers")
    b = MoverBot(tmp_path, mover_parser().parse_args(["--dir", str(tmp_path), "--board-every", "0"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    now = time.time()
    m.get_orig = m.get

    def get(url):
        if "/coins/boards/movers" in url:
            return {"coins": [{"mint": x, "chain_id": SOL, "symbol": x, "created_timestamp": (now - 3600) * 1000, "usd_market_cap": mc,
                               "volume_1h_usd": 20000, "canonical_pool_liquidity_usd": 30000, "holder_count": 400,
                               "top10_share_bps": 2500, "security_verdict": {"verdict": "allow"}} for x, mc in (("BIG", 80000), ("TINY", 5000))]}
        assert "/boards/trending" not in url
        return m.get_orig(url)
    b.get = get
    m.shape["BIG"] = [1.05 ** i for i in range(40)]
    m.price.update(BIG=1.0, TINY=1.0)
    b.step()
    assert [p["mint"] for p in S(b, "v0")["open"]] == ["BIG"] and "Najwięksi gracze #1" in S(b, "v0")["open"][0]["why"]
    s = json.loads((tmp_path / "moverbot_summary.json").read_text(encoding="utf-8"))
    assert s["title"] == "Bot NAJWIĘKSI GRACZE" and b.a.use_stream and b.a.res == "1m"


def test_latest_price_skips_trades_without_price():
    from tools.hold_bot import latest_price
    j = {"trades": [{"priceUsd": None, "blockTimeMs": 3000}, {"priceUsd": "0", "blockTimeMs": 2000}, {"priceUsd": "1.5", "blockTimeMs": 1000}]}
    assert latest_price(lambda url: j, SOL, "X") == (1.5, 1.0)
    assert latest_price(lambda url: {"trades": [{"priceUsd": None, "blockTimeMs": 1}]}, SOL, "X") == (None, None)


def test_time_limit_closes_even_without_new_price(tmp_path):
    m = Market("/coins/boards/graduated")
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--max-hold-h", "0.0006",
                                               "--strategies", "v0"]), get=m.get, alerts=Alerts())
    m.board = [("NEW", SOL, 3.0, "POOL1", 300)]
    m.price["NEW"] = 1.0
    b.step()
    time.sleep(2.3)  # czas wejscia zapisany w pelnych sekundach
    m.board = []
    del m.price["NEW"]  # brak transakcji z cena
    b.a.api_price_every = 0  # bez ceny z pamieci podrecznej
    b.step()
    st = S(b, "v0")
    assert not st["open"] and st["closed"][0]["reason"].startswith("limit czasu (brak nowej ceny")


def test_gradsafe_skips_overheated(tmp_path):
    m = Market("/coins/boards/graduated")
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--name", "gradsafe",
                                               "--max-momentum", "0.30"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    m.board = [("CALM", SOL, 3.0, "P1", 300), ("HOT", SOL, 3.0, "P2", 300)]
    m.shape.update(CALM=[1.02 ** i for i in range(40)], HOT=[1.0] * 36 + [1.2, 1.4, 1.6, 1.8])
    m.price.update(CALM=1.0, HOT=1.0)
    b.step()
    assert [p["mint"] for p in S(b, "v0")["open"]] == ["CALM"]
    w = {x["mint"]: x for x in json.loads((tmp_path / "gradsafe_summary.json").read_text(encoding="utf-8"))["watch"]}
    assert w["HOT"]["why_not"][0].startswith("przegrzana")


def test_partial_take_profit(tmp_path):
    from tools.hold_bot import net_return, tp_price
    m = Market("/coins/boards/graduated")
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "3600", "--name", "gradpart",
                                               "--strategies", "p0,p1", "--max-hold-h", "1"]), get=m.get, alerts=Alerts())
    b.a.api_price_every = 0
    m.price["X"] = 1.0
    for s in b.strats:
        s.enter("X", SOL, "X", "test")
    p0, p1 = S(b, "p0"), S(b, "p1")
    assert abs(p0["open"][0]["target"] - tp_price(1.0, 0.5, 0.03)) < 1e-12
    m.price["X"] = tp_price(1.0, 0.5, 0.03) * 1.01  # +50%: 1/3 sprzedana
    b.step()
    assert abs(p0["open"][0]["parts_left"] - 2 / 3) < 1e-6 and p0["open"][0]["levels_done"] == 1
    m.price["X"] = 1.15  # spadek ponizej +10% po kosztach: p1 sprzedaje reszte, p0 trzyma
    b.step()
    assert p0["open"] and not p1["open"] and p1["closed"][0]["reason"].startswith("ochrona reszty")
    r1 = p1["closed"][0]["result"]
    assert abs(r1 - (1 / 3 * net_return(1.0, tp_price(1.0, 0.5, 0.03) * 1.01, 0.03) + 2 / 3 * net_return(1.0, 1.15, 0.03))) < 1e-9
    m.price["X"] = tp_price(1.0, 1.5, 0.03) * 1.01  # od razu +150%: reszta sprzedana
    b.step()
    assert not p0["open"] and p0["closed"][0]["reason"].startswith("cel +150%") and p0["closed"][0]["result"] > 0.9
    s = json.loads((tmp_path / "gradpart_summary.json").read_text(encoding="utf-8"))
    assert s["strategies"][0]["rules"]["partials"][0] == [0.5, 1 / 3] and s["strategies"][1]["rules"]["protect"] == 0.1


def test_grad_bot_skips_copycat_names_and_names_after_rug(tmp_path):
    from tools.grad_bot import norm_name
    assert norm_name("Jelly-Kit") == norm_name("JELLYKIT") == "jellykit"
    m = Market("/coins/boards/graduated")
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--strategies", "v0", "--block-copies"]),
                get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.a.api_price_every = 0
    m.board = [("JELLYa", SOL, 5.0, "P1", 300)]  # symbol = pierwsze 4 znaki mintu: "JELL"
    m.price["JELLYa"] = 1.0
    b.step()
    assert [p["mint"] for p in S(b, "v0")["open"]] == ["JELLYa"]
    m.board = [("JELLYa", SOL, 5.0, "P1", 300), ("JELLYb", SOL, 1.0, "P2", 300)]  # ta sama nazwa, inny mint
    m.price["JELLYb"] = 1.0
    b.step()
    w = {x["mint"]: x for x in b.watch}
    assert w["JELLYb"]["why_not"][0].startswith("kopia nazwy") and len(S(b, "v0")["open"]) == 1
    st = S(b, "v0")  # strata na nazwie -> blokada nazwy, takze dla pierwszej monety
    st["closed"].insert(0, {**st["open"].pop(0), "exit_ts": int(time.time()), "exit": 0.5, "result": -0.5, "reason": "test"})
    b.step()
    w = {x["mint"]: x for x in b.watch}
    assert w["JELLYa"]["why_not"][0].startswith("nazwa JELL po stracie") and not st["open"]


def test_gradfilt_skips_fast_migrations_and_low_mc(tmp_path):
    m = Market("/coins/boards/graduated")
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--name", "gradfilt",
                                               "--min-launch-grad-min", "5", "--min-mc", "30000"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    base = m.get

    def get(url):
        j = base(url)
        if "/coins/boards/graduated" in url:
            for c in j["coins"]:
                if c["mint"] == "FAST":  # start 3 min przed migracja
                    c["created_timestamp"] = c["graduated_timestamp"] - 3 * 60000
                if c["mint"] == "CHEAP":
                    c["usd_market_cap"] = 12000
        return j
    b.get = get
    m.board = [("OK", SOL, 3.0, "P1", 300), ("FAST", SOL, 3.0, "P2", 300), ("CHEAP", SOL, 3.0, "P3", 300)]
    m.price.update(OK=1.0, FAST=1.0, CHEAP=1.0)
    b.step()
    assert [p["mint"] for p in S(b, "v0")["open"]] == ["OK"]
    w = {x["mint"]: x for x in b.watch}
    assert w["FAST"]["why_not"][0].startswith("migracja 3.0 min po starcie") and w["OK"]["launch_grad_min"] > 5
    assert any(x.startswith("MC $12k") for x in w["CHEAP"]["why_not"])


def test_moonbot_entry_window_and_one_entry_per_coin(tmp_path):
    from tools.moon_bot import MoonBot, parser as moon_parser, rise_and_activity
    bar = lambda p, v=100: (p, p, p, p, v)
    assert rise_and_activity([bar(1.0)] * 13, 300) == (0.0, 4)
    assert rise_and_activity([bar(1.0)] + [bar(2.0, 0)] * 6 + [bar(2.0)] * 6, 300)[1] == 2
    m = Market("/coins/boards/movers")
    b = MoonBot(tmp_path, moon_parser().parse_args(["--dir", str(tmp_path), "--board-every", "0"]), get=m.get, alerts=Alerts())
    b.trend_ttl = 0
    b.a.api_price_every = 0
    now = time.time()
    m.get_orig = m.get

    def get(url):
        if "/coins/boards/movers" in url:
            return {"coins": [{"mint": x, "chain_id": SOL, "symbol": x, "created_timestamp": (now - 3 * 3600) * 1000, "usd_market_cap": 50000,
                               "volume_1h_usd": 30000, "security_verdict": {"verdict": "allow"}} for x in ("TWO", "TEN", "FLAT")]}
        if "/candles/" in url:  # swiece 5 min
            mint = url.split("/")[5].split("?")[0]
            prices = {"TWO": [1.0] * 10 + [1.0 + 0.1 * i for i in range(13)], "TEN": [1.0] * 10 + [1.0 * 1.25 ** i for i in range(13)],
                      "FLAT": [1.0] * 23}[mint]
            return {"candles": candles(prices, 300)}
        return m.get_orig(url)
    b.get = get
    m.price.update(TWO=2.2, TEN=14.0, FLAT=1.0)
    b.step()
    assert [p["mint"] for p in S(b, "m0")["open"]] == ["TWO"]
    w = {x["mint"]: x for x in b.watch}
    assert w["TEN"]["why_not"][0].startswith("wzrost 1 h") and w["FLAT"]["why_not"][0].startswith("wzrost 1 h")
    m.price["TWO"] = 2.2 * 6 * 1.03 / 0.97 * 1.01  # +500% po kosztach -> calosc sprzedana
    b.step()
    st = S(b, "m0")
    assert not st["open"] and st["closed"][0]["result"] > 4.9
    b.step()
    assert not st["open"] and b.watch[0]["why_not"][0].startswith("już kupiona")  # bez ponownego wejscia


def test_fast_migrations_wake_up_board(tmp_path):
    m = Market("/coins/boards/graduated")
    b = GradBot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--board-every", "600", "--fast-migrations"]), get=m.get, alerts=Alerts())
    b.step()
    n = sum("/boards/graduated" in u for u in m.calls)
    b.step()
    assert sum("/boards/graduated" in u for u in m.calls) == n  # bez migracji - czeka 600 s
    (tmp_path / "migrations.json").write_text(json.dumps({"events": [{"mint": "X", "ts": time.time()}]}))
    b.step()
    assert sum("/boards/graduated" in u for u in m.calls) == n + 1 and b.next_board - time.time() < 3  # od razu, potem co 2 s
