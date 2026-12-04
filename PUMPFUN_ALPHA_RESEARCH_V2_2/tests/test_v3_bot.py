"""Bot V3: cechy monety, wyjscie przed zrzutem, pamiec portfeli, stawka, pelny cykl na sztucznym rynku (kontrolowany czas)."""
import json
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.v3_bot import (Memory, V3Bot, buy_sell_ratio, dump_signal, features, kelly_stake, new_buyer_rate,  # noqa: E402
                          parser)

T0 = 1_000_000.0


def tr(ts, side, trader, sol, px=1.0, venue="pump_amm"):
    return {"key": f"{ts}{trader}{side}{sol}", "ts": ts, "side": side, "venue": venue, "tok": sol * 100 / px, "sol": sol, "usd": sol * 100,
            "px": px, "trader": trader}


def test_features_and_creator_flag():
    trades = [tr(T0 - 50, "buy", "C", 1.0, venue="pump")] + [tr(T0 + i, "buy", f"W{i}", 0.5, px=1 + i / 10) for i in range(20)]
    f = features(trades, T0, "C", T0 + 30)
    assert f["buyers"] == 20 and f["top_share"] == 0.05 and not f["creator_sold"] and f["mom"] > 0.9
    f = features(trades + [tr(T0 + 3, "sell", "C", 0.1)], T0, "C", T0 + 30)
    assert f["creator_sold"]


def test_dump_signals():
    early = {"E1", "E2", "E3"}
    assert dump_signal([tr(T0 + 5, "sell", "C", 0.01)], T0, "C", early).startswith("T1")
    assert dump_signal([tr(T0 + 5, "sell", "E1", 0.1)], T0, "C", early) is None  # jeden wczesny - zwykla realizacja zysku
    assert dump_signal([tr(T0 + 5 + i * 5, "sell", f"E{i + 1}", 0.1) for i in range(3)], T0, "C", early).startswith("T2")
    assert dump_signal([tr(T0 + 5 + i * 10, "sell", f"E{i + 1}", 0.1) for i in range(3)], T0, "C", early) is None  # > 15 s
    ser = [tr(T0 + 5 + i * 5, "sell", f"S{i}", 0.2) for i in range(5)]
    assert dump_signal(ser, T0, "C", early, 0.0, lambda a: True).startswith("T3")
    assert dump_signal(ser, T0, "C", early, 0.2, lambda a: True) is None  # cena juz sie ruszyla - to nie ciche rozdzielanie
    assert dump_signal(ser, T0, "C", early, 0.0, lambda a: False) is None  # stare portfele - zwykly handel


def test_buyer_rate_ratio_kelly():
    trades = [tr(T0 + i, "buy", f"N{i}", 0.1) for i in range(10)]
    assert new_buyer_rate(trades, T0 + 9, set()) == 10 and new_buyer_rate(trades, T0 + 9, {"N9"}) == 9
    assert buy_sell_ratio(trades + [tr(T0 + 5, "sell", "Z", 2.0)], T0, T0 + 9) == 0.5
    assert kelly_stake([0.1] * 50, 5, 72) == 5  # za malo transakcji
    assert kelly_stake([0.2, 0.1] * 60, 5, 72) == 5  # < 200 transakcji - stala stawka
    assert kelly_stake([0.2, 0.1] * 110, 5, 72) == 10  # istotna przewaga -> maks. 2x
    assert kelly_stake([0.5, -0.5] * 110, 5, 72) == 5  # brak przewagi


def test_memory(tmp_path):
    m = Memory(tmp_path / "wallet_memory.json")
    coin = {"creator": "C", "early": ["E1", "E2"], "first20": ["E1", "E2", "F"], "dumpers": ["D"], "symbol": "Rug Coin"}
    m.learn(coin, -0.9, True, T0)
    assert m.block("C", [], "x").startswith("twórca") and m.block("Z", ["E1", "D"], "x").startswith("wśród") and m.block("Z", [], "RUGCOIN")
    m.learn({"creator": "G", "first20": ["A", "B"], "symbol": "ok"}, 0.8, False, T0)
    assert m.good_count(["A", "B", "Q"]) == 2
    m.prune(T0 + 2 * 86400)
    assert not m.d["bad_names"] and m.d["bad"]
    m.save()
    assert json.loads((tmp_path / "wallet_memory.json").read_text())["good"]["A"] == 1


class Clock:
    def __init__(self):
        self.t = T0 + 1

    def __call__(self):
        return self.t


class Market:
    """Lista 'graduated' + tasma transakcji jednej monety (format pump.fun)."""

    def __init__(self):
        self.trades, self.creator = [], "CRE"

    def raw(self, t):
        return {"txId": t["key"], "blockTimeMs": t["ts"] * 1000, "side": t["side"], "venue": t["venue"],
                "baseAmount": {"raw": str(int(t["tok"] * 1e6)), "decimals": 6}, "quoteAmount": {"raw": str(int(t["sol"] * 1e9)), "decimals": 9},
                "valueUsd": str(t["usd"]), "priceUsd": str(t["px"] / 100 * 1), "trader": {"address": t["trader"]}}

    def get(self, url):
        if "/boards/graduated" in url:
            return {"coins": [{"mint": "AAApump", "chain_id": "solana:x", "graduated_timestamp": T0 * 1000, "pump_swap_pool": "P",
                               "creator": self.creator, "symbol": "AAA"}]}
        return {"trades": [self.raw(t) for t in self.trades]}


class Ex:
    """Wycena 'Jupitera': cena sprzedazy = self.px (USD/token), kupno po self.px."""

    def __init__(self):
        self.px, self.impact = 0.01, 0.005

    def sol_usd(self):
        return 100.0

    def decimals(self, mint):
        return 6

    def quote(self, i, o, amount):
        if i.startswith("So1"):
            return {"outAmount": str(int(amount / 1e9 * 100 / self.px * 1e6)), "priceImpactPct": str(self.impact)}
        return {"outAmount": str(int(amount / 1e6 * self.px / 100 * 1e9)), "priceImpactPct": "0.001"}

    def exec_price(self, mint, amount, dec, ttl):
        return self.px

    def rpc(self, method, params):  # kazdy portfel 'swiezy' (2 transakcje, przed chwila)
        return [{"blockTime": T0 + 30}, {"blockTime": T0 + 31}], None


def bot(tmp_path):
    a = parser().parse_args(["--dir", str(tmp_path), "--latency-s", "0", "--fee-lamports", "0", "--emergency-tip-lamports", "0"])
    clk, m, ex = Clock(), Market(), Ex()
    return V3Bot(tmp_path, a, get=m.get, executor=ex, clock=clk), clk, m, ex


def test_full_cycle_entry_b_and_dump_exit(tmp_path):
    b, clk, m, ex = bot(tmp_path)
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1.0 + i / 20) for i in range(20)]
    clk.t = T0 + 31
    b.step()
    s = b.st["strategies"]
    assert all(len(s[k]["open"]) == 1 for k in ("BR", "BM", "BS")) and not s["AR"]["open"]
    p = s["BR"]["open"][0]
    assert p["live"]["sol_in"] == 50_000_000 and abs(p["entry"] - 0.01) < 1e-9
    m.trades += [tr(T0 + 40 + i * 4, "sell", f"D{i}", 0.65) for i in range(5)]  # rozdzielanie podazy (cena plaska, swieze portfele)
    clk.t = T0 + 60
    b.step()
    assert not s["BR"]["open"] and s["BR"]["closed"][0]["reason"].startswith("zrzut: T3")
    assert s["BR0"]["open"]  # wariant kontrolny bez wyjscia przed zrzutem trzyma dalej
    assert "CRE" in b.mem.d["bad_creators"]
    rows = [json.loads(x) for x in next((tmp_path / "research" / "v3_shadow").glob("*.jsonl")).read_text(encoding="utf-8").splitlines()]
    assert {r["kind"] for r in rows} == {"check", "exec"} and any(r["kind"] == "check" and r["pass"] for r in rows) and json.loads((tmp_path / "v3sim_summary.json").read_text(encoding="utf-8"))["strategies"]


def test_entry_filters_creator_and_roundtrip(tmp_path):
    b, clk, m, ex = bot(tmp_path)
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4) for i in range(20)] + [tr(T0 + 2, "sell", "CRE", 0.01)]
    clk.t = T0 + 31
    b.step()
    assert not any(s["open"] for s in b.st["strategies"].values()) and b.coins["AAApump"]["why"]["B"] == "twórca sprzedał"
    (tmp_path / "x").mkdir()
    b2, clk2, m2, ex2 = bot(tmp_path / "x")
    m2.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1 + i / 20) for i in range(20)]
    ex2.impact = 0.05  # za duzy wplyw nawet po zmniejszeniu stawki
    clk2.t = T0 + 31
    b2.step()
    assert not b2.st["strategies"]["BR"]["open"] and b2.st["strategies"]["BR"]["blocked"]


def test_rigid_target_scale_and_circuit_breaker(tmp_path):
    b, clk, m, ex = bot(tmp_path)
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1 + i / 20) for i in range(20)]
    clk.t = T0 + 31
    b.step()
    s = b.st["strategies"]
    ex.px = 0.0126  # +26%: S sprzedaje 45%
    clk.t += 5
    b.step()
    assert s["BS"]["open"][0]["levels"] == 1 and s["BS"]["open"][0]["live"]["tokens_left"] < s["BS"]["open"][0]["live"]["tokens"]
    ex.px = 0.016  # +60%: R zamyka
    clk.t += 5
    b.step()
    assert s["BR"]["closed"][0]["reason"] == "cel +50%" and s["BR"]["closed"][0]["live"]["pnl_usd"] > 0
    s["AR"]["losses_row"] = 2
    b.close(s["AR"], {**s["BM"]["open"][0], "live": {**s["BM"]["open"][0]["live"], "sol_out": 0}}, "test", clk.t) if False else None
    sm = s["BM"]
    pm = sm["open"][0]
    pm["live"]["sol_out"] = 0
    sm["losses_row"] = 2
    pm["live"]["tokens_left"] = 0
    b.close(sm, pm, "test", clk.t)
    assert sm["pause_until"] > clk.t and b.risk_block(sm, clk.t).startswith("pauza")


def test_recorder_schedules_and_writes(tmp_path):
    import gzip
    from tools.recorder import Recorder, parser as rparser
    clk = Clock()
    (tmp_path / "forensics_summary.json").write_text(json.dumps({"launches": [{"mint": f"L{i}pump", "ts": T0, "dev_pct": 1} for i in range(40)]}))

    def get(url):
        if "/boards/graduated" in url:
            return {"coins": [{"mint": "Mpump", "chain_id": "solana:x", "graduated_timestamp": T0 * 1000, "symbol": "M"}]}
        return {"trades": [{"blockTimeMs": (T0 + 10) * 1000, "side": "buy", "venue": "pump_amm", "trader": {"address": "W"}, "txId": "t"}], "cursor": None}
    r = Recorder(tmp_path, rparser().parse_args(["--dir", str(tmp_path), "--launch-sample", "0.5"]), get=get, clock=clk)
    r.step()
    assert any(x["key"] == "m:Mpump" for x in r.idx["pending"]) and (tmp_path / "research" / "launches").exists()
    n_l = sum(1 for x in r.idx["pending"] if x["kind"] == "launch")
    assert 5 < n_l < 35  # probka startow
    clk.t = T0 + 3700
    r.step()
    f = list((tmp_path / "research" / "migrations").rglob("Mpump.json.gz"))[0]
    d = json.load(gzip.open(f, "rt", encoding="utf-8"))
    assert d["meta"]["symbol"] == "M" and d["trades"][0]["trader"] == "W"


def test_build_wallet_seed_finds_dumpers_not_victims_or_bots(tmp_path):
    from tools.build_wallet_seed import build

    def t(ts, side, trader, sol, px, venue="pump_amm"):
        return {"ts": ts, "side": side, "venue": venue, "tok": sol * 72 / px, "q": sol, "usd": sol * 72, "px": px, "trader": trader}
    rug = [t(T0 - 300, "buy", "CRE", 1.0, 0.5, "pump")]
    rug += [t(T0 + i, "buy", f"EB{i}", 2.0 - i * 0.1, 1.0 + i * 0.05) for i in range(10)]  # wczesni kupujacy
    rug += [t(T0 + 70, "sell", "EB0", 2.0, 1.4), t(T0 + 75, "sell", "CRE", 0.8, 1.3)]  # EB0 sprzedaje calosc, tworca tez
    rug += [t(T0 + 80 + k, "sell", f"D{k}", 1.5, 1.2 - k * 0.2) for k in range(5)]  # zrzut
    rug += [t(T0 + 90, "sell", "SMALL", 0.1, 0.1)]
    rug += [t(T0 + 60 + k, s, "BOT", 0.6, 1.3, ) for k in range(6) for s in ("buy", "sell")]  # bot arbitrazowy
    ok = [t(T0 + i, "buy", f"G{i}", 0.5, 1.0 + i * 0.01) for i in range(10)] + [t(T0 + 20, "buy", "D4", 0.5, 1.1)]
    for name, rows in (("RUG.json", rug), ("OK.json", ok)):
        (tmp_path / name).write_text(json.dumps(rows))
    seed, det, dumps = build([str(tmp_path / "RUG.json"), str(tmp_path / "OK.json")])
    assert list(dumps) == ["RUG"] and seed["bad_creators"] == {"CRE": int(dumps["RUG"]["crash_ts"])}
    assert {"D0", "D1", "D2", "EB0"} <= set(seed["bad"]) and "D4" not in seed["bad"]  # D4 handluje tez w monecie bez zrzutu
    assert "EB5" not in seed["bad"] and "SMALL" not in seed["bad"] and "BOT" not in seed["bad"]  # ofiara, drobny, bot
    assert "zrzucający" in det["D0"]["roles"]


def test_memory_merges_seed(tmp_path):
    (tmp_path / "seed.json").write_text(json.dumps({"bad": {"X": T0}, "bad_creators": {"Y": T0}}))
    m = Memory(tmp_path / "wallet_memory.json", tmp_path / "seed.json")
    assert m.d["bad"]["X"] == T0 and m.block("Y", [], "z").startswith("twórca")


def test_seed_from_forensics_rigged_launches():
    from tools.build_wallet_seed import add_forensics
    seed, det = {"bad": {}, "bad_creators": {}}, {}
    L = [{"mint": "R1", "ts": T0, "score": 7, "creator": "CR", "bundle_wallets": ["B1", "B2"], "why": ["bundel"],
          "funding": {"creator_funder": "F1", "creator_funder_hub": False}},
         {"mint": "R2", "ts": T0, "score": 7, "creator": "CR2", "bundle_wallets": [], "funding": {"creator_funder": "HUB", "creator_funder_hub": True}},
         {"mint": "OK", "ts": T0, "score": 0, "creator": "GOOD", "bundle_wallets": ["X"]}]
    assert add_forensics(seed, det, L) == 2
    assert set(seed["bad_creators"]) == {"CR", "CR2"} and set(seed["bad"]) == {"B1", "B2", "F1"} and "fundator" in det["F1"]["roles"][0]


def test_partial_variants_levels_and_time_limits(tmp_path):
    b, clk, m, ex = bot(tmp_path)
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1 + i / 20) for i in range(20)]
    clk.t = T0 + 31
    b.step()
    s = b.st["strategies"]
    assert all(len(s[k]["open"]) == 1 for k in ("BP2", "BP5", "BP30", "BP60"))
    ex.px = 0.0155  # +55%: 1/3 sprzedane we wszystkich
    clk.t += 5
    b.step()
    assert all(s[k]["open"][0]["levels"] == 1 for k in ("BP5", "BP30", "BP60"))
    clk.t = T0 + 31 + 125  # po 2 min: BP2 sprzedaje reszte, BP5 trzyma
    b.step()
    assert not s["BP2"]["open"] and s["BP2"]["closed"][0]["reason"].startswith("limit czasu 2 min") and s["BP5"]["open"]
    ex.px = 0.026  # +160%: reszta sprzedana w pozostalych
    clk.t += 5
    b.step()
    b.step()
    b.step()
    assert not s["BP60"]["open"] and s["BP60"]["closed"][0]["live"]["pnl_usd"] > 0


def test_find_dip_and_trailing_and_ladder(tmp_path):
    from tools.v3_bot import find_dip
    base = [tr(T0 + i, "buy", f"U{i}", 0.5, px=1.0 + i * 0.05) for i in range(10)]  # wzrost do 1.45
    fall = [tr(T0 + 10 + i, "sell", f"S{i}", 0.5, px=1.45 - i * 0.08) for i in range(5)]  # spadek do 1.13 (-22%)
    rebound = [tr(T0 + 16 + i, "buy", f"R{i}", 1.0, px=1.13 + i * 0.03) for i in range(4)]  # odbicie do 1.22 przy przewadze kupna
    d = find_dip(base + fall + rebound, T0, 1.0, T0 + 20)
    assert d and d["low"] < d["peak"] * 0.8 and d["last"] >= d["low"] * 1.05
    assert find_dip(base + fall + rebound, T0, 1.3, T0 + 20) is None  # cena ponizej pierwszego wejscia - brak trendu
    assert find_dip(base + fall, T0, 1.0, T0 + 20) is None  # brak odbicia
    b, clk, m, ex = bot(tmp_path)
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1 + i / 20) for i in range(20)]
    clk.t = T0 + 31
    b.step()
    s = b.st["strategies"]
    assert s["BT5"]["open"] and s["BD30"]["open"]
    ex.px = 0.02  # +100%: ruchomy cel uzbrojony
    clk.t += 5
    b.step()
    ex.px = 0.0155  # -22,5% od szczytu -> sprzedaz
    clk.t += 5
    b.step()
    assert s["BT5"]["closed"][0]["reason"].startswith("ruchomy cel") and s["BT5"]["closed"][0]["live"]["pnl_usd"] > 0
    assert "AAApump" in s["BD30"]["dipwatch"]  # po zyskownej sprzedazy - obserwacja dolkow
    p = {"mint": "AAApump", "levels": 0, "cycle": 1, "live": {"tokens": 3000, "tokens_left": 3000}}
    sold = []
    b.sell = lambda st, pos, frac, reason, now, emergency=False, final=False: sold.append((round(frac, 3), reason))
    b.ladder(s["BD30"], p, 0.11, 30, clk.t)
    b.ladder(s["BD30"], p, 0.21, 40, clk.t)
    b.ladder(s["BD30"], p, 0.31, 50, clk.t)
    assert [x[0] for x in sold] == [0.333, 0.333, 1.0] and "+30%" in sold[-1][1]


def test_v3_without_blacklist(tmp_path):
    (tmp_path / "wallet_memory.json").write_text(json.dumps({"bad": {}, "bad_creators": {"CRE": T0}, "good": {}, "bad_names": {}}))
    a = parser().parse_args(["--dir", str(tmp_path), "--latency-s", "0", "--fee-lamports", "0", "--name", "v3sim2", "--no-blacklist"])
    clk, m, ex = Clock(), Market(), Ex()
    b = V3Bot(tmp_path, a, get=m.get, executor=ex, clock=clk)
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1 + i / 20) for i in range(20)]
    clk.t = T0 + 31
    b.step()
    assert b.st["strategies"]["BR"]["open"]  # tworca na czarnej liscie, ale ta kopia nie odrzuca
    assert (tmp_path / "v3sim2_summary.json").exists() and (tmp_path / "research" / "v3sim2_shadow").exists()
    a2 = parser().parse_args(["--dir", str(tmp_path / "main"), "--latency-s", "0", "--fee-lamports", "0"])
    (tmp_path / "main").mkdir()
    (tmp_path / "main" / "wallet_memory.json").write_text(json.dumps({"bad": {}, "bad_creators": {"CRE": T0}, "good": {}, "bad_names": {}}))
    b2 = V3Bot(tmp_path / "main", a2, get=m.get, executor=ex, clock=clk)
    b2.step()
    assert not b2.st["strategies"]["BR"]["open"]  # glowny Bot V3 odrzuca


def test_entry_c_late_momentum(tmp_path):
    b, clk, m, ex = bot(tmp_path)
    # przez pierwsze 30 s brak wzrostu (B odpada), potem od 3. minuty wzrost - wejscie C
    m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.2, px=1.0) for i in range(20)]  # obrot 4 SOL, cena plaska
    clk.t = T0 + 31
    b.step()
    s = b.st["strategies"]
    assert not s["BR"]["open"] and set(k for k in s if k.startswith("C")) == {"CP60", "CT30", "CM", "CM30"}
    clk.t = T0 + 130
    b.step()
    assert not s["CP60"]["open"] and b.coins["AAApump"]["why"]["C"].startswith("cena nie rośnie")
    m.trades += [tr(T0 + 140 + i * 5, "buy", f"L{i}", 0.5, px=1.0 + i * 0.05) for i in range(10)]
    clk.t = T0 + 190
    b.step()
    assert s["CP60"]["open"] and s["CT30"]["open"] and s["CM"]["open"] and s["CM30"]["open"] and "późny ruch" in s["CP60"]["open"][0]["why"]


def test_cm_variants_micro_exit_with_longer_limit(tmp_path):
    from tools.v3_bot import MICRO_LIMITS, STRATS
    assert {"CM", "CM30", "BM30"} <= set(STRATS) and MICRO_LIMITS["CM30"] == 1800 and MICRO_LIMITS["BM"] == 300
    clk = Clock()
    b = V3Bot(tmp_path, parser().parse_args(["--dir", str(tmp_path)]), get=Market().get, executor=Ex(), clock=clk)
    s = b.st["strategies"]["CM30"]
    p = {"mint": "AAApump", "vel_peak": 0, "half_done": False, "dip": None, "last": 1.0, "max": 1.0, "entry": 1.0,
         "live": {"tokens_left": 100, "sol_out": 0, "fills": []}}
    s["open"].append(p)
    b.micro(s, p, {}, [], 0.0, 400, clk.t, MICRO_LIMITS["CM30"])
    assert not b.queue  # po 5 min jeszcze trzyma (BM sprzedalby)
    b.micro(s, p, {}, [], 0.0, 1800, clk.t, MICRO_LIMITS["CM30"])
    assert b.queue and b.queue[-1]["reason"] == "limit czasu 30 min"
    assert "najpóźniej po 30 min" in b.rule_text("CM30")


def test_guards_can_be_disabled_for_data_collection(tmp_path):
    clk = Clock()
    on = V3Bot(tmp_path / "a", parser().parse_args(["--dir", str(tmp_path / "a")]), get=Market().get, executor=Ex(), clock=clk)
    off = V3Bot(tmp_path / "b", parser().parse_args(["--dir", str(tmp_path / "b"), "--pause-s", "0", "--daily-loss-frac", "0"]),
                get=Market().get, executor=Ex(), clock=clk)
    for b in (on, off):
        s = b.st["strategies"]["BM"]
        s.update(pause_until=clk.t + 600, day=int(__import__("tools.live_bot", fromlist=["day_start"]).day_start(clk.t)), day_pnl=-1000.0)
    assert on.risk_block(on.st["strategies"]["BM"], clk.t) == "pauza po 3 stratach z rzędu"
    assert off.risk_block(off.st["strategies"]["BM"], clk.t) is None
    assert "bez pauzy po stratach" in off.rule_text("BM") and "bez dziennego limitu straty" in off.rule_text("BP60")


def test_bm30t_sells_half_at_110_then_keeps_micro_rest(tmp_path):
    from tools.v3_bot import MICRO_LIMITS, MICRO_TP, STRATS
    assert "BM30T" in STRATS and MICRO_LIMITS["BM30T"] == 1800 and MICRO_TP["BM30T"] == 1.1
    clk = Clock()
    b = V3Bot(tmp_path, parser().parse_args(["--dir", str(tmp_path)]), get=Market().get, executor=Ex(), clock=clk)
    s = b.st["strategies"]["BM30T"]
    p = {"mint": "AAApump", "vel_peak": 0, "half_done": False, "dip": None, "last": 2.0, "max": 2.0, "entry": 1.0,
         "live": {"tokens": 100, "tokens_left": 100, "sol_out": 0, "fills": []}}
    s["open"].append(p)
    b.micro(s, p, {}, [], 1.0, 60, clk.t, 1800, MICRO_TP["BM30T"])
    assert not b.queue  # +100% - jeszcze nie
    b.micro(s, p, {}, [], 1.15, 60, clk.t, 1800, MICRO_TP["BM30T"])
    assert len(b.queue) == 1 and b.queue[0]["amount"] == 50 and b.queue[0]["reason"].startswith("+110%: połowa") and not p.get("closing")
    b.micro(s, p, {}, [], 1.3, 70, clk.t, 1800, MICRO_TP["BM30T"])
    assert len(b.queue) == 1  # druga polowa tylko wg mikrostruktury / limitu
    b.micro(s, p, {}, [], 1.3, 1800, clk.t, 1800, MICRO_TP["BM30T"])
    assert b.queue[-1]["reason"] == "limit czasu 30 min" and b.queue[-1]["amount"] == 50
    assert "połowa przy +110%" in b.rule_text("BM30T") and "połowa przy" not in b.rule_text("BM30")


def test_bmi_skips_pump_coins_and_enters_others(tmp_path):
    from tools.v3_bot import MICRO_LIMITS, STRATS
    assert "BMI" in STRATS and MICRO_LIMITS["BMI"] == 300 and "spoza pump.fun" in STRATS["BMI"]
    clk = Clock()
    b = V3Bot(tmp_path, parser().parse_args(["--dir", str(tmp_path)]), get=Market().get, executor=Ex(), clock=clk)
    s = b.st["strategies"]["BMI"]
    b.try_enter("BMI", {"mint": "AAApump", "grp": "pump"}, clk.t)
    assert not b.queue and s["blocked"] == {"moneta z pump.fun": 1}
    b.try_enter("BMI", {"mint": "BBBbags", "grp": "inne"}, clk.t)
    b.try_enter("BM", {"mint": "AAApump", "grp": "pump"}, clk.t)
    assert [q["key"] for q in b.queue] == ["BMI", "BM"]
    assert "tylko monety spoza pump.fun" in b.rule_text("BMI") and "spoza" not in b.rule_text("BM")


def holders_rpc(top_share, owner_is_wallet=True):
    """RPC: podaz 1000; najwieksze konta: pula (wlasciciel = konto programu) 300 i portfel z udzialem top_share."""
    def rpc(method, params):
        if method == "getTokenSupply":
            return {"value": {"amount": "1000"}}, None
        if method == "getTokenLargestAccounts":
            return {"value": [{"address": "ACC_POOL", "amount": "300"}, {"address": "ACC_W", "amount": str(int(top_share * 1000))}]}, None
        if method == "getMultipleAccounts" and params[1]["encoding"] == "jsonParsed":
            own = {"ACC_POOL": "POOL", "ACC_W": "WALLET1"}
            return {"value": [{"data": {"parsed": {"info": {"owner": own[a]}}}} for a in params[0]]}, None
        if method == "getMultipleAccounts":
            prog = {"POOL": "AMMprogram", "WALLET1": "11111111111111111111111111111111" if owner_is_wallet else "Other"}
            return {"value": [{"owner": prog[a]} for a in params[0]]}, None
        if method == "getSignaturesForAddress":
            return [{"blockTime": T0 + 30}, {"blockTime": T0 + 31}], None
        return None, None
    return rpc


def test_top_wallet_share_skips_pools():
    from tools.v3_bot import top_wallet_share
    assert top_wallet_share(holders_rpc(0.6), "M") == (0.6, "WALLET1")
    assert top_wallet_share(holders_rpc(0.6, owner_is_wallet=False), "M") == (0.0, "")  # tylko konta programow
    assert top_wallet_share(lambda m, p: (None, "blad"), "M") == (None, None)


def test_v3_50_blocks_coin_with_dominant_wallet(tmp_path):
    for share, opened in ((0.92, False), (0.2, True)):
        d = tmp_path / str(share)
        d.mkdir()
        a = parser().parse_args(["--dir", str(d), "--latency-s", "0", "--fee-lamports", "0", "--name", "v3sim50", "--max-holder-share", "0.5"])
        clk, m, ex = Clock(), Market(), Ex()
        ex.rpc = holders_rpc(share)
        b = V3Bot(d, a, get=m.get, executor=ex, clock=clk)
        m.trades = [tr(T0 + 1 + i, "buy", f"W{i}", 0.4, px=1.0 + i / 20) for i in range(20)]
        clk.t = T0 + 31
        b.step()
        assert bool(b.st["strategies"]["BM"]["open"]) is opened
        if not opened:
            assert b.coins["AAApump"]["why"]["B"].startswith("jeden portfel ma 92%")
        assert b.mem_ro and not (d / "wallet_memory.json").exists()  # kopia czyta pamiec Bota V3, nie zapisuje
    s = json.loads((tmp_path / "0.2" / "v3sim50_summary.json").read_text(encoding="utf-8"))
    assert s["title"].startswith("Bot V3-50") and "≥ 50% podaży" in s["entry_rule"]


def test_perf_counters_in_summary(tmp_path):
    clk = Clock()
    b = V3Bot(tmp_path, parser().parse_args(["--dir", str(tmp_path)]), get=Market().get, executor=Ex(), clock=clk)
    b.step()
    s = json.loads((tmp_path / "v3sim_summary.json").read_text(encoding="utf-8"))
    assert s["perf"]["steps"] == 1 and set(s["perf"]["missed"]) == {"A", "B"} and "pozycje" in s["perf"]["phase_max"]


def test_rpc_budget_limits_slow_node(tmp_path):
    clk = Clock()
    ex = Ex()
    calls = []

    def slow_rpc(method, params):
        calls.append(method)
        time.sleep(0.05)
        return [], None
    ex.rpc = slow_rpc
    b = V3Bot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--rpc-budget-s", "0.1"]), get=Market().get, executor=ex, clock=clk)
    b.step()
    b.rpc_budget = b.a.rpc_budget_s
    for i in range(10):
        b.fresh_wallet(f"W{i}", clk.t)
    assert 2 <= len(calls) <= 3 and b.perf["rpc_skipped"] >= 7


def test_net_stats_records_hosts():
    from tools import net_stats
    net_stats.record("https://mainnet.helius-rpc.com/?api-key=x", 6.0, ok=False)
    h = net_stats.snapshot()["hosts"]["mainnet.helius-rpc.com"]
    assert h["n"] >= 1 and h["errors"] >= 1 and h["slow"] >= 1 and "api-key" not in str(net_stats.snapshot())


def test_closing_position_requeued_after_restart(tmp_path):
    clk = Clock()
    b = V3Bot(tmp_path, parser().parse_args(["--dir", str(tmp_path)]), get=Market().get, executor=Ex(), clock=clk)
    s = b.st["strategies"]["CM"]
    p = {"mint": "AAApump", "entry": 1.0, "last": 1.0, "max": 1.0, "min": 1.0, "since": clk.t, "entry_ts": clk.t, "closing": "limit czasu 5 min",
         "live": {"tokens": 100, "tokens_left": 100, "sol_out": 0, "dec": 6, "fills": []}}
    s["open"].append(p)
    b.manage(clk.t)  # kolejka pusta (jak po restarcie) - sprzedaz zlecona ponownie
    assert len(b.queue) == 1 and b.queue[0]["reason"] == "limit czasu 5 min" and p["closing"] == "limit czasu 5 min"
    b.manage(clk.t)
    assert len(b.queue) == 1


def test_live_migrations_from_feed(tmp_path, monkeypatch):
    import io
    import tools.v3_bot as V
    clk = Clock()
    rows = {"migrations": [{"mint": "LIVEpump", "ts": clk.t - 1.0, "sig": "S"}]}
    monkeypatch.setattr(V.urllib.request, "urlopen", lambda url, timeout=2: io.BytesIO(json.dumps(rows).encode()))
    b = V3Bot(tmp_path, parser().parse_args(["--dir", str(tmp_path), "--feed-url", "http://feed"]), get=Market().get, executor=Ex(), clock=clk)
    b.live_migrations(clk.t)
    c = b.coins["LIVEpump"]
    assert c["t0"] == clk.t - 1.0 and c["live"] and c["creator"] is None and b.src["live_migrations"] == 1
    b.live_migrations(clk.t)
    assert b.src["live_migrations"] == 1  # bez duplikatu
