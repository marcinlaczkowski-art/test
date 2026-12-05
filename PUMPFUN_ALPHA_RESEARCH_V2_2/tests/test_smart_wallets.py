"""Smart money z tasm: wczesni kupujacy udanych monet, probka kontrolna, boty pomijane, test na pozniejszym dniu, Birdeye opcjonalnie."""
import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.smart_wallets import birdeye_enrich, build, early_buyers, parser, wilson_lb  # noqa: E402

WSOL = "So11111111111111111111111111111111111111112"
T0 = 1_796_256_000


def tr(ts, side, venue, trader, sol):
    return {"ts": int(ts * 1000), "side": side, "venue": venue, "base": "1000000000", "base_dec": 6,
            "quote": str(int(sol * 1e9)), "quote_dec": 9, "quote_mint": WSOL, "usd": None, "px": None, "trader": trader}


def put(root, sub, day, mint, meta, trades):
    p = root / sub / day / f"{mint}.json.gz"
    p.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as f:
        json.dump({"meta": meta, "trades": trades}, f)


def test_early_buyers_excludes_creator_late_small_and_post_migration():
    trades = [tr(T0, "buy", "pump", "DEV", 1), tr(T0 + 5, "buy", "pump", "A", 0.5), tr(T0 + 6, "buy", "pump", "TINY", 0.01),
              tr(T0 + 700, "buy", "pump", "LATE", 1), tr(T0 + 30, "sell", "pump", "A", 0.2)]
    from tools.build_wallet_seed import norm
    e, mig, pnl = early_buyers([norm(t) for t in trades], {"ts": T0, "creator": "DEV"}, 600, 0.05)
    assert e == {"A": 5.0} and not mig and abs(pnl["A"] + 0.3) < 1e-9


def test_build_smart_list_and_out_of_sample_check(tmp_path):
    root = tmp_path / "research"
    d1, d2 = "2026-12-03", "2026-12-04"
    # dzien 1: SMART wczesnie w 3 udanych (pelne tasmy krzywej), w probce 1 nieudana; DUMB w 6 nieudanych probki
    for i in range(3):
        put(root, "migration_curves", d1, f"W{i}pump", {"created_timestamp": (T0 + i * 100) * 1000, "creator": "C"},
            [tr(T0 + i * 100 + 10, "buy", "pump", "SMART", 0.5), tr(T0 + i * 100 + 900, "sell", "pump_amm", "SMART", 2.0)])
    for i in range(6):
        put(root, "launch_tapes", d1, f"L{i}pump", {"ts": T0 + i * 50, "creator": "C"},
            [tr(T0 + i * 50 + 20, "buy", "pump", "DUMB", 0.3)] + ([tr(T0 + i * 50 + 30, "buy", "pump", "SMART", 0.2)] if i == 0 else []))
    for i in range(30):  # tlo: probka bez obu portfeli
        put(root, "launch_tapes", d1, f"B{i}pump", {"ts": T0, "creator": "C"}, [tr(T0 + 5, "buy", "pump", f"X{i}", 0.1)])
    # dzien 2 (test): moneta z SMART migruje (migracja w tasmie), moneta bez - nie
    put(root, "launch_tapes", d2, "T1pump", {"ts": T0 + 86400, "creator": "C"},
        [tr(T0 + 86410, "buy", "pump", "SMART", 0.5), tr(T0 + 87000, "buy", "pump_amm", "Z", 1)])
    put(root, "launch_tapes", d2, "T2pump", {"ts": T0 + 86400, "creator": "C"}, [tr(T0 + 86410, "buy", "pump", "Y", 0.5)])
    a = parser().parse_args(["--lift", "1.0"])
    r = build(root, tmp_path / "smart_wallets.json", a)
    sm = {x["wallet"]: x for x in r["smart"]}
    assert "SMART" in sm and "DUMB" not in sm
    assert sm["SMART"]["hits"] == 4 and sm["SMART"]["miss_est"] == 10.0  # 1 pudlo w probce / 0.1
    v = r["validation"]
    assert v["test_day"] == d2 and v["with_smart"] == 1 and v["with_smart_rate"] == 1.0 and v["without_smart_rate"] == 0.0
    assert r["birdeye"]["note"].startswith("brak")
    assert json.loads((tmp_path / "smart_wallets.json").read_text(encoding="utf-8"))["stats"]["coins"] == 41


def test_birdeye_enrich_counts_smart_trader_tags_once_per_mint():
    st = {"done": {}, "wallets": {}}
    resp = {"success": True, "data": {"items": [{"owner": "A", "tags": ["smart_trader"], "totalPnl": 120.5},
                                                {"owner": "B", "tags": ["sniper"], "totalPnl": -3}]}}
    urls = []

    def get(u):
        urls.append(u)
        return resp
    n = birdeye_enrich(st, ["M1", "M2", "M1"], "k", 5, get=get, sleep=lambda s: None)
    assert n == 2 and "address=M1" in urls[0] and "sort_by=total_pnl" in urls[0]
    assert st["wallets"]["A"] == {"smart_trader": 2, "top": 2, "pnl_usd": 241.0} and st["wallets"]["B"]["smart_trader"] == 0
    assert birdeye_enrich(st, ["M1", "M2"], "k", 5, get=get, sleep=lambda s: None) == 0


def test_wilson():
    assert wilson_lb(0, 0) == 0.0 and 0 < wilson_lb(4, 14) < 4 / 14


def test_recorder_curve_tape_for_every_migration(tmp_path):
    from tools.recorder import Recorder, parser as rparser
    t = {"now": T0}
    sinces = []

    def get(url):
        if "/boards/graduated" in url:
            return {"coins": [{"mint": "Mpump", "chain_id": "solana:x", "graduated_timestamp": T0 * 1000,
                               "created_timestamp": (T0 - 1800) * 1000, "symbol": "M"}]}
        sinces.append(url)
        return {"trades": [{"blockTimeMs": (T0 - 1790) * 1000, "side": "buy", "venue": "pump", "trader": {"address": "W"}, "txId": "t"}],
                "cursor": None}
    r = Recorder(tmp_path, rparser().parse_args(["--dir", str(tmp_path), "--seed-every-s", "1e12"]), get=get, clock=lambda: t["now"])
    r.step()
    assert "migration_curve" in {x["kind"] for x in r.idx["pending"]}
    t["now"] = T0 + 200
    r.step()
    f = list((tmp_path / "research" / "migration_curves").rglob("Mpump.json.gz"))[0]
    assert json.load(gzip.open(f, "rt", encoding="utf-8"))["trades"][0]["trader"] == "W"


def test_external_wallets_checked_on_our_tapes(tmp_path):
    root = tmp_path / "research"
    put(root, "migration_curves", "2026-12-03", "Wpump", {"created_timestamp": T0 * 1000, "creator": "C"}, [tr(T0 + 10, "buy", "pump", "KOL", 0.5)])
    put(root, "launch_tapes", "2026-12-03", "Lpump", {"ts": T0, "creator": "C"}, [tr(T0 + 10, "buy", "pump", "KOL", 0.5)])
    ext = tmp_path / "ext.json"
    ext.write_text(json.dumps({"wallets": [{"address": "KOL", "label": "k"}, {"address": "NONE", "label": "n"}]}), encoding="utf-8")
    r = build(root, tmp_path / "s.json", parser().parse_args(["--external", str(ext)]))
    e = {x["wallet"]: x for x in r["external"]}
    assert e["KOL"]["hits"] == 1 and e["KOL"]["miss_sample"] == 1 and e["KOL"]["hit_rate"] == round(1 / 11, 4)
    assert e["NONE"]["early_buys"] == 0 and e["NONE"]["hit_rate"] is None
