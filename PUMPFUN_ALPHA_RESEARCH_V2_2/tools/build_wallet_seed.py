"""
Czarna lista portfeli ze zrzutow w danych historycznych -> data/wallet_memory_seed.json (wczytywana przez Bota V3) + szczegoly.

Zrzut: po migracji cena spada o >= 90% w ciagu 15 min od szczytu (transakcje >= $1). Dla kazdego zrzutu:
  * zrzucajacy - portfele, ktore w oknie [szczyt - 2 min, dno + 30 s] sprzedaly razem >= --min-sold SOL (10 najwiekszych),
  * wczesni sprzedajacy - z 10 najwiekszych kupujacych w pierwszej minucie po migracji ci, ktorzy do dna sprzedali >= 50% kupionych
    tokenow (ofiary, ktore trzymaly, nie trafiaja na liste),
  * tworca (pierwszy kupujacy na krzywej, gdy tasma siega startu) - tylko jesli sprzedal przed dnem.
Portfele, ktore handlowaly tez w monetach BEZ zrzutu (np. boty arbitrazowe, agregatory), sa pomijane - inaczej filtr odrzucalby wszystko.

Wejscie: katalog z tasmami (*.json albo *.json.gz z nagrywania tools/recorder.py: {"meta", "trades"}), wiele katalogow.
  python tools/build_wallet_seed.py --tapes /data/paper/research/migrations --out data/wallet_memory_seed.json
"""
import argparse
import glob
import gzip
import json
import os
import time
from collections import defaultdict

POST = ("pump_amm", "meteora_damm_v2")
CURVE = ("pump", "meteora_dbc")


def norm(r):
    """Transakcja w jednym formacie: ts (s), side, venue, tok, sol, usd, px, trader."""
    if "tok" in r:  # format skryptow badawczych
        sol = (r["usd"] / 72.0) if r.get("usd") else (r.get("q") or 0)  # quote bywa innym tokenem niz SOL - liczymy z USD
        return {"ts": r["ts"], "side": r["side"], "venue": r["venue"], "tok": r["tok"], "sol": sol, "usd": r.get("usd") or sol * 72,
                "px": r.get("px"), "trader": r.get("trader")}
    tok = int(r.get("base") or 0) / 10 ** int(r.get("base_dec") or 0)
    q = int(r.get("quote") or 0) / 10 ** int(r.get("quote_dec") or 0)
    usd = float(r.get("usd") or 0)
    sol = usd / 72.0 if usd else (q if (r.get("quote_mint") or "So11111111111111111111111111111111111111112").startswith("So111") else 0)
    return {"ts": (r.get("ts") or 0) / 1000, "side": r.get("side"), "venue": r.get("venue"), "tok": tok, "sol": sol, "usd": usd or sol * 72,
            "px": float(r["px"]) if r.get("px") else (usd / tok if tok and usd else None), "trader": r.get("trader")}


def load(path):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        d = json.load(f)
    rows = d["trades"] if isinstance(d, dict) else d
    meta = d.get("meta", {}) if isinstance(d, dict) else {}
    return sorted((norm(r) for r in rows if r.get("trader") or r.get("trader") is None), key=lambda t: t["ts"]), meta


def find_dump(trades):
    s = [(t["ts"], t["px"]) for t in trades if t["venue"] in POST and t["px"] and t["usd"] >= 1.0]
    if len(s) < 5:
        return None
    pk_t, pk = s[0]
    for t, p in s:
        if p > pk:
            pk_t, pk = t, p
        if p <= pk * 0.1 and t - pk_t <= 900:
            return pk_t, t
    return None


def analyse(trades, meta, min_sold):
    """(role -> {portfel: sprzedane SOL}, dane zrzutu) albo None, gdy brak zrzutu."""
    d = find_dump(trades)
    if not d:
        return None
    peak, crash = d
    post = [t for t in trades if t["venue"] in POST]
    t0 = post[0]["ts"]
    sold = defaultdict(float)
    for t in trades:
        if t["side"] == "sell" and peak - 120 <= t["ts"] <= crash + 30 and t["trader"]:
            sold[t["trader"]] += t["sol"]
    nb, ns = defaultdict(int), defaultdict(int)
    for t in trades:
        (nb if t["side"] == "buy" else ns)[t["trader"]] += 1
    bot = {a for a in nb if nb[a] >= 5 and ns[a] >= 5}  # wiele kupn i sprzedazy w jednej monecie - bot arbitrazowy/market maker
    dumpers = {a: round(v, 3) for a, v in sorted(sold.items(), key=lambda kv: -kv[1]) if v >= min_sold and a not in bot}
    dumpers = dict(list(dumpers.items())[:10])
    bought, buy_sol, sold_tok = defaultdict(float), defaultdict(float), defaultdict(float)
    for t in post:
        if not t["trader"]:
            continue
        if t["side"] == "buy" and t["ts"] <= t0 + 60:
            bought[t["trader"]] += t["tok"]
            buy_sol[t["trader"]] += t["sol"]
        elif t["side"] == "sell" and t["ts"] <= crash:
            sold_tok[t["trader"]] += t["tok"]
    early = [a for a, _ in sorted(buy_sol.items(), key=lambda kv: -kv[1])[:10]]
    early_sellers = {a: round(buy_sol[a], 3) for a in early if bought[a] and sold_tok[a] >= 0.5 * bought[a] and a not in bot}
    creator = meta.get("creator")
    if not creator and trades and trades[0]["venue"] in CURVE:
        creator = trades[0]["trader"]
    creator_sold = bool(creator) and any(t["side"] == "sell" and t["trader"] == creator and t["ts"] <= crash for t in trades)
    return {"dumpers": dumpers, "early_sellers": early_sellers, "creator": creator if creator_sold else None,
            "peak_ts": peak, "crash_ts": crash, "drop_s": round(crash - peak), "t0": t0}


def add_forensics(seed, details, launches, min_score=4):
    """Ustawione starty z naszego monitora forensics (bundel w slocie create, rozeslanie na swieze portfele, wspolny fundator):
    tworca -> tworcy na czarnej liscie; portfele z bundla i fundator tworcy (o ile nie jest 'hubem', np. gielda) -> portfele."""
    n = 0
    for x in launches:
        if (x.get("score") or 0) < min_score:
            continue
        n += 1
        ts = int(x.get("ts") or 0)
        why = "; ".join(x.get("why") or [])
        fund = x.get("funding") if isinstance(x.get("funding"), dict) else {}
        roles = [(x.get("creator"), "twórca ustawionego startu", "bad_creators")]
        roles += [(w, "portfel z bundla ustawionego startu", "bad") for w in x.get("bundle_wallets") or []]
        if fund.get("creator_funder") and not fund.get("creator_funder_hub"):
            roles.append((fund["creator_funder"], "fundator twórcy ustawionego startu", "bad"))
        for a, role, cat in roles:
            if not a:
                continue
            seed[cat][a] = max(seed[cat].get(a, 0), ts)
            d = details.setdefault(a, {"coins": [], "n_coins": 0, "sold_sol": 0.0, "roles": []})
            d["coins"].append({"mint": x["mint"], "role": role, "score": x.get("score"), "why": why, "ts": ts})
            d["n_coins"] = len({c["mint"] for c in d["coins"]})
            if role not in d["roles"]:
                d["roles"].append(role)
    seed["rigged_launches"] = seed.get("rigged_launches", 0) + n
    return n


def build(files, min_sold=0.5, symbols=None):
    dumps, active = {}, defaultdict(int)
    for f in files:
        try:
            trades, meta = load(f)
        except (OSError, ValueError, KeyError):
            continue
        mint = meta.get("mint") or os.path.basename(f).split(".")[0]
        r = analyse(trades, meta, min_sold)
        if r:
            dumps[mint] = {**r, "symbol": meta.get("symbol") or (symbols or {}).get(mint)}
        else:  # moneta bez zrzutu: zapamietaj aktywne portfele (boty, agregatory)
            for t in trades:  # takze krzywa - wspolne konta platform startowych nie moga trafic na liste
                if t["trader"]:
                    active[t["trader"]] += 1
    bad, creators, details = {}, {}, defaultdict(lambda: {"coins": [], "sold_sol": 0.0, "roles": set()})
    for mint, r in dumps.items():
        for role, ws in (("zrzucający", r["dumpers"]), ("wczesny sprzedający", r["early_sellers"])):
            for a, v in ws.items():
                if active.get(a):
                    continue
                bad[a] = max(bad.get(a, 0), int(r["crash_ts"]))
                x = details[a]
                x["coins"].append({"mint": mint, "symbol": r.get("symbol"), "role": role, "sol": v, "ts": int(r["crash_ts"])})
                x["sold_sol"] += v if role == "zrzucający" else 0
                x["roles"].add(role)
        if r["creator"] and not active.get(r["creator"]):
            creators[r["creator"]] = int(r["crash_ts"])
            details[r["creator"]]["roles"].add("twórca")
            details[r["creator"]]["coins"].append({"mint": mint, "symbol": r.get("symbol"), "role": "twórca", "ts": int(r["crash_ts"])})
    det = {a: {"coins": v["coins"], "n_coins": len({c["mint"] for c in v["coins"]}), "sold_sol": round(v["sold_sol"], 2),
               "roles": sorted(v["roles"])} for a, v in details.items()}
    return {"generated": int(time.time()), "dumps": len(dumps), "bad": bad, "bad_creators": creators}, det, dumps


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tapes", nargs="+", required=True, help="katalogi z tasmami (*.json, *.json.gz)")
    ap.add_argument("--out", default="data/wallet_memory_seed.json")
    ap.add_argument("--details", default="data/dump_wallets.json")
    ap.add_argument("--min-sold", type=float, default=0.5)
    ap.add_argument("--forensics", nargs="*", default=[], help="pliki forensics_summary.json (ustawione starty)")
    ap.add_argument("--min-score", type=int, default=4, help="minimalna ocena ustawionego startu z forensics")
    a = ap.parse_args()
    files = [f for d in a.tapes for f in glob.glob(os.path.join(d, "**", "*.json*"), recursive=True)]
    seed, det, dumps = build(files, a.min_sold)
    launches = {}
    for f in a.forensics:
        try:
            for x in json.load(open(f, encoding="utf-8")).get("launches") or []:
                launches[x["mint"]] = x
        except (OSError, ValueError):
            continue
    add_forensics(seed, det, launches.values(), a.min_score)
    for p, obj in ((a.out, seed), (a.details, {"generated": seed["generated"], "dumps": dumps, "wallets": det})):
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
    print(f"plikow {len(files)}, zrzutow {seed['dumps']}, ustawionych startow {seed.get('rigged_launches', 0)}, "
          f"portfeli na czarnej liscie {len(seed['bad'])}, tworcow {len(seed['bad_creators'])}")


if __name__ == "__main__":
    main()
