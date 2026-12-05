"""
Smart money z naszych danych (tylko odczyt, bez transakcji): portfele, ktore WCZESNIE kupuja monety pump.fun, ktore potem migruja.

Dane (nagrywa tools/recorder.py):
  * research/launch_tapes/  - losowa probka --sample startow (ulamek), pelna tasma pierwszej godziny -> monety udane i nieudane,
  * research/migration_curves/ - KAZDA migracja: tasma krzywej od startu -> wszyscy wczesni kupujacy monet udanych,
  * research/migrations/   - lista migracji (moneta z probki, ktora zmigrowala pozniej niz po godzinie, tez jest udana).
Wczesny zakup: pierwszy zakup portfela na krzywej <= --early-s po starcie, >= --min-buy SOL, przed migracja; bez tworcy.

Ocena (probka kontrolna, bo udane monety mamy wszystkie, a nieudane tylko w probce):
  trafienia H = udane monety z wczesnym zakupem (wszystkie), pudla N = nieudane w probce / --sample (szacunek na calosc),
  skutecznosc = H / (H + N), dolna granica Wilsona (95%) - z malej liczby monet nie wyciagamy wnioskow.
  Pomijamy portfele obecne w > --bot-share monet probki (boty / snajpery wszystkiego).
Sprawdzenie bez zagladania w przyszlosc: lista z dni wczesniejszych, test na ostatnim dniu probki -
  odsetek migracji monet z >= 1 portfelem z listy wsrod wczesnych kupujacych vs reszta.

Zewnetrzne zrodlo (opcjonalne): Birdeye GET /defi/v2/tokens/top_traders (plan darmowy Standard, 30 CU, 1 zapytanie/s) dla
zmigrowanych monet - portfele z tagiem 'smart_trader' (etykieta algorytmiczna Birdeye). Tylko gdy jest BIRDEYE_API_KEY.

  python tools/smart_wallets.py --research /data/paper/research --out /data/paper/smart_wallets.json
"""
import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.build_wallet_seed import CURVE, POST, load  # noqa: E402

BIRDEYE = "https://public-api.birdeye.so"


def wilson_lb(h, n, z=1.96):
    if n <= 0:
        return 0.0
    p = h / n
    return max(0.0, (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n))


def early_buyers(trades, meta, early_s, min_buy):
    """-> ({portfel: sekundy od startu}, czy migracja w tasmie, saldo SOL portfeli w tasmie)."""
    t0 = meta.get("ts") or ((meta.get("created_timestamp") or 0) / 1000) or (trades[0]["ts"] if trades else 0)
    mig = next((t["ts"] for t in trades if t["venue"] in POST), None)
    creator = meta.get("creator")
    out, pnl = {}, defaultdict(float)
    for t in trades:
        w = t.get("trader")
        if not w:
            continue
        pnl[w] += t["sol"] if t["side"] == "sell" else -t["sol"]
        if (t["side"] == "buy" and t["venue"] in CURVE and w != creator and w not in out and t["sol"] >= min_buy
                and t["ts"] - t0 <= early_s and (mig is None or t["ts"] < mig)):
            out[w] = round(t["ts"] - t0, 1)
    return out, mig is not None, {w: round(pnl[w], 4) for w in out}  # saldo tylko wczesnych (pamiec)


def scan(research, a, days=None):
    """-> lista monet: {mint, day, src, migrated, early{}, pnl{}}; days - tylko te dni (None = wszystkie)."""
    root = Path(research)
    migrated = {p.name.split(".")[0] for p in (root / "migrations").rglob("*.json.gz")}
    coins = {}
    for src in ("migration_curves", "launch_tapes"):
        for p in sorted((root / src).rglob("*.json.gz")):
            d, mint = p.parent.name, p.name.split(".")[0]
            if days is not None and d not in days:
                continue
            try:
                trades, meta = load(str(p))
            except (OSError, ValueError, KeyError):
                continue
            early, mig_in_tape, pnl = early_buyers(trades, meta, a.early_s, a.min_buy)
            c = coins.get(mint)
            if c is None:
                coins[mint] = {"mint": mint, "day": d, "src": {src}, "migrated": src == "migration_curves" or mig_in_tape or mint in migrated,
                               "early": early, "pnl": pnl}
            else:
                c["src"].add(src)
                c["migrated"] = True
                c["early"] = {**early, **c["early"]}
    return list(coins.values())


def score(coins, a):
    sample = [c for c in coins if "launch_tapes" in c["src"]]
    n_sample = max(1, len(sample))
    seen = defaultdict(int)
    for c in sample:
        for w in c["early"]:
            seen[w] += 1
    bots = {w for w, n in seen.items() if n / n_sample > a.bot_share and n >= 5}
    st = defaultdict(lambda: {"hits": 0, "miss_sample": 0, "pnl_sol": 0.0, "delay_s": []})
    for c in coins:
        is_sample = "launch_tapes" in c["src"]
        for w, dt in c["early"].items():
            if w in bots:
                continue
            if c["migrated"]:
                st[w]["hits"] += 1
            elif is_sample:
                st[w]["miss_sample"] += 1
            else:
                continue
            st[w]["pnl_sol"] += c["pnl"].get(w, 0.0)
            st[w]["delay_s"].append(dt)
    base_mig = sum(1 for c in sample if c["migrated"]) / n_sample
    out = []
    for w, s in st.items():
        miss = s["miss_sample"] / a.sample
        n = s["hits"] + miss
        lb = wilson_lb(s["hits"], n) if n else 0.0
        out.append({"wallet": w, "hits": s["hits"], "miss_est": round(miss, 1), "hit_rate": round(s["hits"] / n, 4) if n else 0.0,
                    "wilson_lb": round(lb, 4), "pnl_sol": round(s["pnl_sol"], 3),
                    "median_delay_s": sorted(s["delay_s"])[len(s["delay_s"]) // 2] if s["delay_s"] else None})
    smart = [x for x in out if x["hits"] >= a.min_hits and x["wilson_lb"] >= a.lift * base_mig and x["pnl_sol"] > 0]
    smart.sort(key=lambda x: (-x["wilson_lb"], -x["hits"]))
    return smart, {"coins": len(coins), "sample_coins": len(sample), "base_migration_rate": round(base_mig, 5),
                   "wallets_scored": len(out), "bots_skipped": len(bots)}


def validate(research, a):
    """Lista z dni < ostatni dzien probki, test na ostatnim dniu (tylko probka - bez zaburzenia udanymi monetami)."""
    root = Path(research)
    days = sorted({p.parent.name for p in (root / "launch_tapes").rglob("*.json.gz")})
    if len(days) < 2:
        return {"note": "za malo dni danych (potrzeba >= 2)"}
    train, test = set(days[:-1]), days[-1]
    smart, _ = score(scan(research, a, train), a)
    sw = {x["wallet"] for x in smart}
    test_coins = [c for c in scan(research, a, {test}) if "launch_tapes" in c["src"]]
    w = [c for c in test_coins if sw & set(c["early"])]
    wo = [c for c in test_coins if not (sw & set(c["early"]))]

    def rate(cs):
        return round(sum(1 for c in cs if c["migrated"]) / len(cs), 4) if cs else None
    return {"train_days": sorted(train), "test_day": test, "smart_wallets_train": len(sw), "test_coins": len(test_coins),
            "with_smart": len(w), "with_smart_migrated": sum(1 for c in w if c["migrated"]), "with_smart_rate": rate(w),
            "without_smart": len(wo), "without_smart_migrated": sum(1 for c in wo if c["migrated"]), "without_smart_rate": rate(wo)}


# ---------------------------------------------------------------- Birdeye (opcjonalnie)
def birdeye_top(mint, key, get=None):
    q = urllib.parse.urlencode({"address": mint, "time_frame": "24h", "sort_type": "desc", "sort_by": "total_pnl", "offset": 0, "limit": 10})
    url = f"{BIRDEYE}/defi/v2/tokens/top_traders?{q}"
    if get:
        return get(url)
    req = urllib.request.Request(url, headers={"X-API-KEY": key, "x-chain": "solana", "accept": "application/json",
                                               "User-Agent": "research-client"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, ValueError, TimeoutError):
        return None


def birdeye_enrich(state, mints, key, max_calls, get=None, sleep=time.sleep):
    """state: {"done": {mint: ts}, "wallets": {portfel: {"smart_trader": n, "top": n, "pnl_usd": suma}}} - aktualizowany."""
    calls = 0
    for m in mints:
        if m in state["done"] or calls >= max_calls:
            continue
        j = birdeye_top(m, key, get)
        calls += 1
        if not isinstance(j, dict) or not j.get("success"):
            continue
        state["done"][m] = int(time.time())
        for it in (j.get("data") or {}).get("items") or []:
            w = it.get("owner")
            if not w:
                continue
            x = state["wallets"].setdefault(w, {"smart_trader": 0, "top": 0, "pnl_usd": 0.0})
            x["top"] += 1
            x["pnl_usd"] = round(x["pnl_usd"] + float(it.get("totalPnl") or 0), 2)
            if "smart_trader" in (it.get("tags") or []):
                x["smart_trader"] += 1
        sleep(1.1)  # plan Standard: 1 zapytanie/s
    return calls


def external_check(coins, path, a):
    """Portfele polecane publicznie (data/external_wallets.json): jak wypadaja w NASZYCH danych (wczesne zakupy, migracje)."""
    try:
        ext = {w["address"]: w.get("label") for w in json.loads(Path(path).read_text(encoding="utf-8"))["wallets"]}
    except (OSError, ValueError, KeyError):
        return []
    st = {w: {"wallet": w, "label": l, "early_buys": 0, "hits": 0, "miss_sample": 0} for w, l in ext.items()}
    for c in coins:
        for w in ext.keys() & c["early"].keys():
            st[w]["early_buys"] += 1
            if c["migrated"]:
                st[w]["hits"] += 1
            elif "launch_tapes" in c["src"]:
                st[w]["miss_sample"] += 1
    for x in st.values():
        n = x["hits"] + x["miss_sample"] / a.sample
        x["hit_rate"] = round(x["hits"] / n, 4) if n else None
    try:  # wynik weryfikacji z lancucha (tools/verify_wallets.py), jesli jest
        ver = {v["wallet"]: v for v in json.loads(Path(path).with_name("external_wallets_verified.json").read_text(encoding="utf-8"))["results"]}
    except (OSError, ValueError, KeyError):
        ver = {}
    for w, x in st.items():
        v = ver.get(w) or {}
        x.update({k: v.get(k) for k in ("verdict", "closed", "realized_sol", "win_rate", "median_hold_s", "tx_per_day", "pump_share")})
    return sorted(st.values(), key=lambda x: (-x["hits"], -x["early_buys"]))


def build(research, out, a, get=None, sleep=time.sleep):
    coins = scan(research, a)
    smart, stats = score(coins, a)
    res = {"generated": int(time.time()), "rule": {k: getattr(a, k) for k in ("early_s", "min_buy", "sample", "min_hits", "lift", "bot_share")},
           "stats": stats, "validation": validate(research, a), "smart": smart[: a.top],
           "external": external_check(coins, a.external, a)}
    key = os.environ.get("BIRDEYE_API_KEY") or ""
    bpath = Path(out).with_name("birdeye_traders.json")
    try:
        bst = json.loads(bpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        bst = {"done": {}, "wallets": {}}
    if key:
        mig = sorted((c for c in coins if c["migrated"]), key=lambda c: c["day"], reverse=True)
        calls = birdeye_enrich(bst, [c["mint"] for c in mig], key, a.birdeye_max_calls, get, sleep)
        bpath.with_suffix(".tmp").write_text(json.dumps(bst), encoding="utf-8")
        os.replace(bpath.with_suffix(".tmp"), bpath)
        res["birdeye"] = {"calls": calls, "coins_done": len(bst["done"]), "wallets": len(bst["wallets"])}
    else:
        res["birdeye"] = {"note": "brak BIRDEYE_API_KEY - zrodlo wylaczone"}
    ext = bst.get("wallets") or {}
    for x in res["smart"]:
        e = ext.get(x["wallet"])
        x["birdeye_smart_trader"] = bool(e and e["smart_trader"])
    res["birdeye_smart_traders"] = sorted(([w, e["smart_trader"], e["top"], e["pnl_usd"]] for w, e in ext.items() if e["smart_trader"]),
                                          key=lambda r: (-r[1], -r[3]))[: a.top]
    p = Path(out)
    p.with_suffix(".tmp").write_text(json.dumps(res), encoding="utf-8")
    os.replace(p.with_suffix(".tmp"), p)
    return res


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--research", default="paper_trading/research")
    ap.add_argument("--out", default="paper_trading/smart_wallets.json")
    ap.add_argument("--early-s", type=float, default=600.0, help="wczesny zakup: tyle s po starcie")
    ap.add_argument("--min-buy", type=float, default=0.05, help="min. zakup SOL")
    ap.add_argument("--sample", type=float, default=0.10, help="ulamek startow z tasma (recorder --launch-sample)")
    ap.add_argument("--min-hits", type=int, default=2, help="min. udanych monet z wczesnym zakupem")
    ap.add_argument("--lift", type=float, default=3.0, help="dolna granica skutecznosci >= tyle x bazowy odsetek migracji")
    ap.add_argument("--bot-share", type=float, default=0.05, help="pomijamy portfele obecne w > tylu monet probki")
    ap.add_argument("--top", type=int, default=300)
    ap.add_argument("--external", default=str(Path(__file__).resolve().parent.parent / "data" / "external_wallets.json"),
                    help="portfele polecane publicznie - sprawdzane na naszych danych")
    ap.add_argument("--birdeye-max-calls", type=int, default=200, help="maks. zapytan Birdeye na przebudowe")
    return ap


if __name__ == "__main__":
    args = parser().parse_args()
    r = build(args.research, args.out, args)
    print(json.dumps({k: r[k] for k in ("stats", "validation", "birdeye")}, indent=1))
