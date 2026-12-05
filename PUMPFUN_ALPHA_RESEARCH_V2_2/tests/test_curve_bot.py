"""Bot KRZYWA: wzor krzywej, wykrycie przejscia progu, kupno/sprzedaz na krzywej, sprzedaz po migracji (kontrolowany czas i wezel)."""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.curve_bot import CurveBot, curve_buy, curve_sell, decode_curve_full, parser  # noqa: E402

T0 = 1_000_000.0
L = 10 ** 9
MINT = "Coin1111111111111111111111111111111111pump"


def acc(real_sol, complete=False, vt=None):
    vs = int((30 + real_sol) * L)
    vt = vt or int(30 * 1_073_000_000 * 10 ** 6 / (30 + real_sol))
    data = bytes(8) + vt.to_bytes(8, "little") + vs.to_bytes(8, "little") + bytes(8) + int(real_sol * L).to_bytes(8, "little") \
        + bytes(8) + bytes([1 if complete else 0]) + bytes(157)
    return {"data": [base64.b64encode(data).decode(), "base64"]}


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


class Ex:
    def __init__(self):
        self.out = None  # wycena Jupitera po migracji (lamporty) albo None

    def sol_usd(self):
        return 100.0

    def quote(self, i, o, amount):
        return None if self.out is None else {"outAmount": str(self.out), "inAmount": str(amount)}


def make(tmp_path, launches=None):
    clock, ex, state = Clock(), Ex(), {"real": {}, "complete": set()}

    def rpc(method, params):
        assert method == "getMultipleAccounts"
        return {"value": [acc(state["real"][a], a in state["complete"]) if a in state["real"] else None for a in params[0]]}, None
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"launches": launches or [{"mint": MINT, "ts": T0 - 60, "curve": "CURVE1", "score": 1}]}))
    a = parser().parse_args(["--dir", str(tmp_path)])
    b = CurveBot(tmp_path, a, get=lambda u: {"coins": []}, executor=ex, clock=clock, rpc=rpc)
    return b, clock, ex, state


def run(b, clock, secs, step=2):
    for _ in range(int(secs / step)):
        clock.t += step
        b.step()


def test_curve_math():
    cv = decode_curve_full(base64.b64decode(acc(45)["data"][0]))
    assert abs(cv["real_sol"] - 45) < 1e-9 and not cv["complete"]
    tok = curve_buy(cv, L // 10, 125)
    back = curve_sell({**cv, "vs": cv["vs"] + L // 10, "vt": cv["vt"] - tok}, tok, 125)
    assert 0.97 * L // 10 < back < 0.98 * L // 10  # dwie oplaty 1,25% - kupno i natychmiastowa sprzedaz oddaje ok. 97,5%


def test_crossing_buy_and_stop_loss(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 28.0
    run(b, clock, 12)
    assert b.cnt["crossings"] == 0 and not b.held()
    st["real"]["CURVE1"] = 31.0  # przejscie progu 30 widziane z 28 -> kupno K30 po opoznieniu
    run(b, clock, 6)
    k30 = b.st["strategies"]["K30"]
    assert b.cnt["crossings"] == 1 and len(k30["open"]) == 1 and not b.st["strategies"]["K45"]["open"]
    assert k30["open"][0]["feat"]["score"] == 1
    st["real"]["CURVE1"] = 5.0  # zrzut na krzywej -> strata, sprzedaz po krzywej
    run(b, clock, 8)
    assert not k30["open"] and k30["closed"][0]["reason"] == "strata −30%" and k30["closed"][0]["live"]["fills"][-1]["venue"] == "krzywa"
    assert k30["closed"][0]["result"] < -0.5
    s = json.loads((tmp_path / "curvesim_summary.json").read_text(encoding="utf-8"))
    assert s["bot"] == "curvesim" and s["strategies"][0]["live_stats"]["closed"] == 1


def test_seen_above_and_overshoot_no_buy(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 50.0  # pierwszy odczyt juz powyzej 30 i 45 - bez wejscia
    run(b, clock, 12)
    assert b.cnt["seen_above"] == 2 and not b.held()
    st["real"]["CURVE1"] = 72.0  # 50 -> 72: prog 60 przeskoczony o 12 (> 10) - bez wejscia; prog 70 przekroczony o 2 - wejscie
    run(b, clock, 6)
    assert b.cnt["overshoot"] == 1 and b.st["strategies"]["K70"]["open"] and not b.st["strategies"]["K60"]["open"]


def test_take_profit_and_migration_exit(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 40.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 46.0
    run(b, clock, 6)
    assert b.st["strategies"]["K45"]["open"] and b.st["strategies"]["K45M"]["open"]
    st["real"]["CURVE1"] = 84.0  # mocny wzrost - K45 sprzedaje przy +50% na krzywej
    run(b, clock, 6)
    k45 = b.st["strategies"]["K45"]
    assert not k45["open"] and k45["closed"][0]["reason"] == "cel +50%" and k45["closed"][0]["result"] > 0.5
    st["complete"].add("CURVE1")  # migracja: K45M czeka 120 s, potem sprzedaz wg Jupitera (najpierw brak trasy - ponawia)
    p = b.st["strategies"]["K45M"]["open"][0]
    ex.out = None
    run(b, clock, 20)
    assert b.st["strategies"]["K45M"]["open"]
    ex.out = int(p["live"]["sol_in"] * 1.8)
    run(b, clock, 130)
    k45m = b.st["strategies"]["K45M"]
    assert not k45m["open"] and k45m["closed"][0]["live"]["fills"][-1]["venue"] == "PumpSwap" and k45m["closed"][0]["migrated"]


def test_buy_cancelled_when_migrated_during_latency(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 68.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 71.0
    clock.t += 2
    b.step()  # decyzja K70
    st["complete"].add("CURVE1")
    run(b, clock, 4)
    assert b.cnt["cancelled_migrated"] >= 1 and not b.st["strategies"]["K70"]["open"]


def test_reset(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 28.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 31.0
    run(b, clock, 6)
    assert b.held()
    (tmp_path / "curvesim_RESET").write_text("1")
    run(b, clock, 2)
    assert not b.held() and b.st["started"] == int(clock.t) and list((tmp_path / "archive").iterdir())


def test_blind_sell_after_30s(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 28.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 31.0
    run(b, clock, 6)
    kb = b.st["strategies"]["K30B"]
    assert len(kb["open"]) == 1
    st["real"]["CURVE1"] = 5.0  # strata - K30 sprzedaje (stop-loss), K30B czeka do 30 s
    run(b, clock, 8)
    assert not b.st["strategies"]["K30"]["open"] and kb["open"]
    st["real"]["CURVE1"] = 40.0
    run(b, clock, 30)
    assert not kb["open"] and kb["closed"][0]["reason"] == "w ciemno po 30 s" and kb["closed"][0]["live"]["fills"][-1]["venue"] == "krzywa"
    assert 30 <= kb["closed"][0]["exit_ts"] - kb["closed"][0]["entry_ts"] <= 36


def test_half_at_50_then_trailing_rest(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 40.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 46.0
    run(b, clock, 6)
    kh = b.st["strategies"]["K45H"]
    p = kh["open"][0]
    st["real"]["CURVE1"] = 70.0  # > +50% - sprzedaz polowy, reszta zostaje
    run(b, clock, 8)
    assert kh["open"] and p["half_done"] and abs(p["live"]["tokens_left"] - p["live"]["tokens"] / 2) <= 1 and p["live"]["sol_out"] > 0
    st["real"]["CURVE1"] = 84.0  # nowy szczyt - reszta trzymana
    run(b, clock, 8)
    assert kh["open"]
    st["real"]["CURVE1"] = 55.0  # cena reszty < 70% szczytu - sprzedaz reszty
    run(b, clock, 8)
    c = kh["closed"][0]
    assert not kh["open"] and c["reason"].startswith("reszta: ruchomy cel") and c["live"]["tokens_left"] == 0 and len(c["live"]["fills"]) == 3
    assert c["result"] > 0.3


def test_half_variant_stop_loss_before_half(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 40.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 46.0
    run(b, clock, 6)
    st["real"]["CURVE1"] = 10.0
    run(b, clock, 8)
    kh = b.st["strategies"]["K45H"]
    assert not kh["open"] and kh["closed"][0]["reason"] == "strata −30%"


def test_coin_already_trading_off_curve_is_skipped(tmp_path):
    b, clock, ex, st = make(tmp_path)
    b.get = lambda u: {"trades": [{"venue": "pump_amm"}]} if "/trades/" in u else {"coins": []}
    st["real"]["CURVE1"] = 58.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 62.0  # "przejscie progu 60" - ale moneta handlowana na PumpSwap: odczyt krzywej nie jest cena rynkowa
    run(b, clock, 6)
    assert not b.held() and b.cnt["off_curve"] >= 1 and MINT in b.dropped


def test_void_mint_removed_from_results(tmp_path):
    from tools.curve_bot import VOID_MINTS
    bad = next(iter(VOID_MINTS))
    pos = {"mint": bad, "entry_ts": 1, "live": {"pnl_usd": 139.68}}
    (tmp_path / "curvesim_state.json").write_text(json.dumps({"strategies": {"K60": {"open": [], "closed": [pos, {**pos, "mint": "OK"}]}}}))
    b, clock, ex, st = make(tmp_path)
    s = b.st["strategies"]["K60"]
    assert [p["mint"] for p in s["closed"]] == ["OK"] and s["void"][0]["pnl_usd"] == 139.68


def test_void_single_position_only_in_its_strategy(tmp_path):
    from tools.curve_bot import VOID_POS
    ((k, m), _why), = VOID_POS.items()
    pos = {"mint": m, "entry_ts": 1, "live": {"pnl_usd": 1705.24}}
    (tmp_path / "curvesim_state.json").write_text(json.dumps({"strategies": {k: {"open": [], "closed": [pos]}, "K45": {"open": [], "closed": [pos]}}}))
    b, clock, ex, st = make(tmp_path)
    assert not b.st["strategies"][k]["closed"] and b.st["strategies"][k]["void"][0]["pnl_usd"] == 1705.24
    assert len(b.st["strategies"]["K45"]["closed"]) == 1


def test_absurd_jupiter_quote_capped_by_trade_prices(tmp_path):
    b, clock, ex, st = make(tmp_path)
    st["real"]["CURVE1"] = 40.0
    run(b, clock, 12)
    st["real"]["CURVE1"] = 46.0
    run(b, clock, 6)
    p = b.st["strategies"]["K45M"]["open"][0]
    tok = p["live"]["tokens"] / 10 ** 6
    fair = p["live"]["sol_in"] / 1e9 * 0.6 / tok  # realnie -40%
    trades = [{"baseAmount": {"raw": str(10 ** 12), "decimals": 6}, "valueNative": str(fair * 10 ** 6)} for _ in range(5)]
    b.get = lambda u: {"trades": trades} if "/trades/" in u else {"coins": []}
    st["complete"].add("CURVE1")
    ex.out = p["live"]["sol_in"] * 336  # fikcyjna wycena 336x
    run(b, clock, 140)
    c = b.st["strategies"]["K45M"]["closed"][0]
    assert -0.5 < c["live"]["result"] < -0.3 and b.cnt["quote_capped"] >= 1


def acc_pct(p):
    """Konto krzywej przy postepie p (0..1): sprzedane p * 793,1 mln tokenow ze standardowej krzywej."""
    init, vt0 = 793_100_000 * 10 ** 6, 1_073_000_000 * 10 ** 6
    vt = int(vt0 - init * p)
    vs = int(30 * L * vt0 / vt)
    data = bytes(8) + vt.to_bytes(8, "little") + vs.to_bytes(8, "little") + int(init * (1 - p)).to_bytes(8, "little") \
        + (vs - 30 * L).to_bytes(8, "little") + bytes(8) + bytes([0]) + bytes(157)
    return {"data": [base64.b64encode(data).decode(), "base64"]}


def make98(tmp_path):
    clock, ex, state = Clock(), Ex(), {"p": {}}

    def rpc(method, params):
        return {"value": [acc_pct(state["p"][a]) if a in state["p"] else None for a in params[0]]}, None
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"launches": [{"mint": MINT, "ts": T0 - 60, "curve": "CURVE1"}]}))
    a = parser().parse_args(["--dir", str(tmp_path), "--name", "curve98", "--progress-entry", "98"])
    return CurveBot(tmp_path, a, get=lambda u: {"coins": []}, executor=ex, clock=clock, rpc=rpc), clock, state


def test_progress_decoded():
    cv = decode_curve_full(base64.b64decode(acc_pct(0.98)["data"][0]))
    assert abs(cv["progress"] - 0.98) < 1e-6 and 78 < cv["real_sol"] < 80  # 98% postepu = ok. 79 SOL w krzywej


def test_curve98_buys_on_progress_crossing(tmp_path):
    b, clock, st = make98(tmp_path)
    assert set(b.st["strategies"]) == {"Q98", "Q98T", "Q98M", "Q98B", "Q98H"}
    st["p"]["CURVE1"] = 0.96
    run(b, clock, 12)
    assert not b.held()
    st["p"]["CURVE1"] = 0.985
    run(b, clock, 6)
    q = b.st["strategies"]["Q98"]["open"]
    assert len(q) == 1 and q[0]["feat"]["progress"] == 98.5 and "postępu" in q[0]["why"]
    s = json.loads((tmp_path / "curve98_summary.json").read_text(encoding="utf-8"))
    assert s["bot"] == "curve98" and s["strategies"][0]["name"].startswith("krzywa ≥ 98%")
    assert not (tmp_path / "curvesim_summary.json").exists()


def test_curve98_seen_above_or_overshoot_no_buy(tmp_path):
    b, clock, st = make98(tmp_path)
    st["p"]["CURVE1"] = 0.99  # pierwszy odczyt juz powyzej 98% - bez wejscia
    run(b, clock, 12)
    assert b.cnt["seen_above"] == 1 and not b.held()
    (tmp_path / "x").mkdir()
    b2, clock2, st2 = make98(tmp_path / "x")
    st2["p"]["CURVE1"] = 0.95
    run(b2, clock2, 12)
    st2["p"]["CURVE1"] = 0.997  # przeskok 95 -> 99,7% (> 98 + 1,5) - bez wejscia
    run(b2, clock2, 6)
    assert b2.cnt["overshoot"] == 1 and not b2.held()


def test_standard_curve_rejects_other_curve_types():
    from tools.curve_bot import standard_curve
    assert standard_curve(decode_curve_full(base64.b64decode(acc(79)["data"][0])))
    # krzywa innego typu (np. moneta ...ETCH): 0,02 SOL w krzywej, rezerwy niezgodne z pump.fun
    assert not standard_curve(decode_curve_full(base64.b64decode(acc(0.02, vt=10 ** 12)["data"][0])))


USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
VT0, INIT = 1_073_000_000 * 10 ** 6, 793_100_000 * 10 ** 6


def acc_q(progress, vs0):
    """Krzywa pump.fun w innej walucie: vs0 = wirtualna waluta na starcie (najmniejsze jednostki)."""
    sold = int(INIT * progress)
    vt, rt = VT0 - sold, INIT - sold
    vs = vs0 * VT0 // vt
    data = bytes(8) + vt.to_bytes(8, "little") + vs.to_bytes(8, "little") + rt.to_bytes(8, "little") + (vs - vs0).to_bytes(8, "little") \
        + bytes(8) + bytes([0]) + bytes(157)
    return {"data": [base64.b64encode(data).decode(), "base64"]}, vs / vt


def make_all(tmp_path, coins, curves):
    clock, ex = Clock(), Ex()
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"launches": []}))

    def rpc(method, params):
        return {"value": [curves.get(a) for a in params[0]]}, None
    a = parser().parse_args(["--dir", str(tmp_path), "--name", "curve98", "--progress-entry", "98", "--all-quotes", "--launchlab"])
    b = CurveBot(tmp_path, a, get=lambda u: {"coins": coins} if "/boards/" in u else {"trades": []}, executor=ex, clock=clock, rpc=rpc)
    return b, clock, ex


def test_usdc_curve_entry_at_market_price(tmp_path):
    from tools.curve_bot import pump_curve
    coin = {"mint": MINT, "chain_id": "solana:x", "program": "pump", "quote_mint": USDC, "progress_bps": 9700,
            "created_timestamp": (T0 - 600) * 1000, "symbol": "U"}
    curves = {}
    b, clock, ex = make_all(tmp_path, [coin], curves)
    addr = b.addr(MINT)
    curves[addr], _ = acc_q(0.97, 3000 * 10 ** 6)  # 3000 USDC = 30 SOL przy 100 $/SOL
    run(b, clock, 6)
    assert pump_curve(b.coins[MINT]["curve"]) and abs(b.coins[MINT]["curve"]["real_sol"] - b.coins[MINT]["curve"]["rs"] / 1e8) < 1e-6
    curves[addr], px = acc_q(0.983, 3000 * 10 ** 6)
    run(b, clock, 6)
    p = b.st["strategies"]["Q98"]["open"][0]
    assert p["live"]["group"] == "pump/USDC" and p["feat"]["quote"] == "USDC"
    assert 1.0 < p["entry"] / px < 1.03  # cena wejscia w USD = cena z krzywej + oplaty (nie 1000x nizsza)


def test_other_quote_rate_from_board_price(tmp_path):
    q = "Dv6gAZG7kAQhxNmXMWGRDELQ2RJKhrBKrVLcQifepump"
    coin = {"mint": MINT, "chain_id": "solana:x", "program": "pump", "quote_mint": q, "progress_bps": 9700,
            "created_timestamp": (T0 - 600) * 1000, "symbol": "Q"}
    curves = {}
    b, clock, ex = make_all(tmp_path, [coin], curves)
    curves[b.addr(MINT)], px_q = acc_q(0.97, 1_500_000_000)
    coin["price_usd"] = px_q * 1e6 * 2e-6  # waluta krzywej warta 2e-6 $ za najmniejsza jednostke
    run(b, clock, 4)
    assert abs(b.qrate(q) - 2e-6 / 100 * 1e9) < 1e-6
    curves[b.addr(MINT)], px_q = acc_q(0.983, 1_500_000_000)
    run(b, clock, 6)
    p = b.st["strategies"]["Q98"]["open"][0]
    assert 1.0 < p["entry"] / (px_q * 2e-6 * 1e6) < 1.03



def test_big_quote_curve_above_100_sol_equivalent(tmp_path):
    """Krzywa w wBTC warta ~1,6x krzywej SOL (np. Satoshi Coin 5.12: ok. 110 SOL przy 94%) - nie odrzucamy jej limitem 100 SOL."""
    q = "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh"
    coin = {"mint": MINT, "chain_id": "solana:x", "program": "pump", "quote_mint": q, "progress_bps": 9700,
            "created_timestamp": (T0 - 600) * 1000, "symbol": "SAT"}
    curves = {}
    b, clock, ex = make_all(tmp_path, [coin], curves)
    curves[b.addr(MINT)], px_q = acc_q(0.97, 1_500_000_000)
    coin["price_usd"] = px_q * 1e6 * 3.2e-6
    run(b, clock, 4)
    curves[b.addr(MINT)], px_q = acc_q(0.983, 1_500_000_000)
    run(b, clock, 6)
    p = b.st["strategies"]["Q98"]["open"][0]
    assert p["live"]["fills"][0]["real_sol"] > 100

def test_launchlab_from_board_progress_and_jupiter(tmp_path):
    coin = {"mint": "LLab111111111111111111111111111111111bonk", "chain_id": "solana:x", "program": "raydium_launchpad",
            "platform": "bonk", "quote_mint": "So11111111111111111111111111111111111111112", "progress_bps": 9700,
            "created_timestamp": (T0 - 600) * 1000, "symbol": "BONKY", "base_decimals": 6}
    b, clock, ex = make_all(tmp_path, [coin], {})
    run(b, clock, 6)
    coin["progress_bps"] = 9850
    ex.out = 1_000_000 * 10 ** 6
    run(b, clock, 8)
    p = b.st["strategies"]["Q98B"]["open"][0]
    assert p["live"]["group"] == "LaunchLab (bonk)" and p["live"]["fills"][0]["venue"] == "Jupiter"
    ex.out = int(0.06 * L)
    run(b, clock, 40)
    c = b.st["strategies"]["Q98B"]["closed"][0]
    assert c["reason"] == "w ciemno po 30 s" and c["live"]["fills"][-1]["venue"] == "Jupiter"


def test_z_exit_first_profit_after_migration(tmp_path):
    from tools.curve_bot import progress_strats
    assert list(progress_strats(99, "ZMB")) == ["Q99Z", "Q99M", "Q99B"]
    clock, ex = Clock(), Ex()
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"launches": [{"mint": MINT, "ts": T0 - 60, "curve": "CURVE1"}]}))
    state = {"real": 84.0, "complete": False}
    INIT_T = 793_100_000 * 10 ** 6

    def rpc(method, params):
        sold = int(INIT_T * state["real"] / 85.0)
        vt = VT0 - sold
        vs = 30 * L * VT0 // vt
        data = bytes(8) + vt.to_bytes(8, "little") + vs.to_bytes(8, "little") + (INIT_T - sold).to_bytes(8, "little") \
            + (vs - 30 * L).to_bytes(8, "little") + bytes(8) + bytes([1 if state["complete"] else 0]) + bytes(157)
        return {"value": [{"data": [base64.b64encode(data).decode(), "base64"]} for _ in params[0]]}, None
    a = parser().parse_args(["--dir", str(tmp_path), "--name", "curve99", "--progress-entry", "99", "--exits", "ZMB"])
    b = CurveBot(tmp_path, a, get=lambda u: {"coins": []}, executor=ex, clock=clock, rpc=rpc)
    state["real"] = 83.9  # ~98,7%
    run(b, clock, 6)
    state["real"] = 84.25  # ~99,1% -> kupno
    run(b, clock, 6)
    z = b.st["strategies"]["Q99Z"]
    assert len(z["open"]) == 1
    state["complete"] = True  # migracja; wycena Jupitera na razie ponizej wejscia - czekamy
    ex.out = int(z["open"][0]["live"]["sol_in"] * 0.9)
    run(b, clock, 10)
    assert z["open"] and not z["closed"]
    ex.out = int(z["open"][0]["live"]["sol_in"] * 1.2)  # pierwszy zysk -> sprzedaz
    run(b, clock, 8)
    assert z["closed"] and z["closed"][0]["reason"].startswith("zysk po migracji")


def test_curve94_no_stop_loss_sell_at_migration(tmp_path):
    from tools.curve_bot import progress_strats
    assert list(progress_strats(94, "LN")) == ["Q94L", "Q94N"]
    clock, ex = Clock(), Ex()
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"launches": [{"mint": MINT, "ts": T0 - 60, "curve": "CURVE1"}]}))
    state = {"real": 84.0, "complete": False}
    INIT_T = 793_100_000 * 10 ** 6

    def rpc(method, params):
        sold = int(INIT_T * state["real"] / 85.0)
        vt = VT0 - sold
        vs = 30 * L * VT0 // vt
        data = bytes(8) + vt.to_bytes(8, "little") + vs.to_bytes(8, "little") + (INIT_T - sold).to_bytes(8, "little") \
            + (vs - 30 * L).to_bytes(8, "little") + bytes(8) + bytes([1 if state["complete"] else 0]) + bytes(157)
        return {"value": [{"data": [base64.b64encode(data).decode(), "base64"]} for _ in params[0]]}, None
    a = parser().parse_args(["--dir", str(tmp_path), "--name", "curve94", "--progress-entry", "94", "--exits", "LN"])
    b = CurveBot(tmp_path, a, get=lambda u: {"coins": []}, executor=ex, clock=clock, rpc=rpc)
    state["real"] = 79.5  # ~93,5%
    run(b, clock, 6)
    state["real"] = 80.2  # ~94,4% -> kupno
    run(b, clock, 6)
    z, lq = b.st["strategies"]["Q94N"], b.st["strategies"]["Q94L"]
    assert len(z["open"]) == 1 and len(lq["open"]) == 1
    state["real"] = 30.0  # wahniecie -65% na krzywej - bez stop-lossa nic nie sprzedajemy
    run(b, clock, 10)
    assert z["open"] and lq["open"] and not z["closed"] and not lq["closed"]
    state["real"] = 84.0
    state["complete"] = True  # migracja; wycena Jupitera na razie ponizej wejscia - czekamy
    ex.out = int(z["open"][0]["live"]["sol_in"] * 0.9)
    run(b, clock, 10)
    assert z["open"] and not z["closed"]
    assert lq["open"] and not lq["closed"]  # L: migracja to nie wycofanie plynnosci - trzymamy dalej
    ex.out = int(z["open"][0]["live"]["sol_in"] * 1.2)  # pierwszy zysk -> sprzedaz
    run(b, clock, 8)
    assert z["closed"] and z["closed"][0]["reason"].startswith("zysk po migracji")


def test_curve94_hold_until_liquidity_withdrawn(tmp_path):
    clock, ex = Clock(), Ex()
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"launches": [{"mint": MINT, "ts": T0 - 60, "curve": "CURVE1"}]}))
    state = {"real": 79.5, "complete": False}
    INIT_T = 793_100_000 * 10 ** 6
    dex = {"liq": None}

    def rpc(method, params):
        sold = int(INIT_T * state["real"] / 85.0)
        vt = VT0 - sold
        vs = 30 * L * VT0 // vt
        data = bytes(8) + vt.to_bytes(8, "little") + vs.to_bytes(8, "little") + (INIT_T - sold).to_bytes(8, "little") \
            + (vs - 30 * L).to_bytes(8, "little") + bytes(8) + bytes([1 if state["complete"] else 0]) + bytes(157)
        return {"value": [{"data": [base64.b64encode(data).decode(), "base64"]} for _ in params[0]]}, None

    def get(u):
        if "dexscreener" in u:
            return {"pairs": [] if dex["liq"] is None else [{"baseToken": {"address": MINT}, "liquidity": {"usd": dex["liq"]}}]}
        return {"coins": []}
    a = parser().parse_args(["--dir", str(tmp_path), "--name", "curve94", "--progress-entry", "94", "--exits", "LN", "--liq-check-s", "0"])
    b = CurveBot(tmp_path, a, get=get, executor=ex, clock=clock, rpc=rpc)
    run(b, clock, 6)
    state["real"] = 80.2
    run(b, clock, 6)
    lq = b.st["strategies"]["Q94L"]
    assert len(lq["open"]) == 1
    state["complete"] = True  # migracja: L trzyma dalej (bez limitu czasu), DexScreener jeszcze nie widzi puli
    ex.out = int(lq["open"][0]["live"]["sol_in"] * 0.5)
    run(b, clock, 20)
    assert lq["open"]
    dex["liq"] = 25_000.0
    clock.t += 7200  # 2 h pozniej - dalej trzymane
    run(b, clock, 4)
    assert lq["open"] and lq["open"][0]["liq_max"] == 25_000
    dex["liq"] = 40.0  # pula oprozniona -> zamkniecie, wynik -100%
    run(b, clock, 6)
    c = lq["closed"][0]
    assert c["reason"].startswith("płynność wycofana") and c["result"] < -0.99


def test_curve94_half_at_profit_then_trailing(tmp_path):
    clock, ex = Clock(), Ex()
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"launches": [{"mint": MINT, "ts": T0 - 60, "curve": "CURVE1"}]}))
    state = {"real": 79.5, "complete": False}
    INIT_T = 793_100_000 * 10 ** 6
    dex = {"liq": None}

    def rpc(method, params):
        sold = int(INIT_T * state["real"] / 85.0)
        vt = VT0 - sold
        vs = 30 * L * VT0 // vt
        data = bytes(8) + vt.to_bytes(8, "little") + vs.to_bytes(8, "little") + (INIT_T - sold).to_bytes(8, "little") \
            + (vs - 30 * L).to_bytes(8, "little") + bytes(8) + bytes([1 if state["complete"] else 0]) + bytes(157)
        return {"value": [{"data": [base64.b64encode(data).decode(), "base64"]} for _ in params[0]]}, None

    def get(u):
        if "dexscreener" in u:
            return {"pairs": [] if dex["liq"] is None else [{"baseToken": {"address": MINT}, "liquidity": {"usd": dex["liq"]}}]}
        return {"coins": []}
    a = parser().parse_args(["--dir", str(tmp_path), "--name", "curve94", "--progress-entry", "94", "--exits", "S", "--liq-check-s", "0"])
    b = CurveBot(tmp_path, a, get=get, executor=ex, clock=clock, rpc=rpc)
    run(b, clock, 6)
    state["real"] = 80.2
    run(b, clock, 6)
    st = b.st["strategies"]["Q94S"]
    assert len(st["open"]) == 1
    sol_in = st["open"][0]["live"]["sol_in"]
    state["complete"] = True
    dex["liq"] = 25_000.0
    ex.out = int(sol_in * 0.8)  # po migracji strata - bez stop-lossa trzyma
    run(b, clock, 30)
    assert st["open"] and not st["open"][0].get("half_done")
    ex.out = int(sol_in * 1.2)  # pierwszy zysk -> sprzedaz polowy
    run(b, clock, 30)
    p = st["open"][0]
    assert p.get("half_done") and len([f for f in p["live"]["fills"] if f["side"] == "sprzedaż"]) == 1
    ex.out = int(sol_in * 1.0)  # reszta rosnie (nowy szczyt)
    run(b, clock, 30)
    assert st["open"]
    ex.out = int(sol_in * 0.6)  # -40% od szczytu -> sprzedaz reszty
    run(b, clock, 30)
    c = st["closed"][0]
    assert c["reason"].startswith("reszta: ruchomy cel") and len(c["live"]["fills"]) == 3
