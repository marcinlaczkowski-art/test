"""
Weryfikacja polecanych portfeli smart money z lancucha (tylko odczyt, publiczny RPC, bez kluczy):
  * aktywnosc: liczba transakcji i tempo (tx/dzien) z ostatnich podpisow - bardzo wysokie tempo = bot,
  * wynik: ostatnie --tx udanych transakcji -> zmiana SOL portfela (z opata) i tokenow per moneta;
    pozycja zamknieta = sprzedal >= 90% kupionych tokenow w oknie; zrealizowany wynik SOL, odsetek zyskownych, mediana trzymania,
  * pump.fun: ile transakcji dotyka programu pump.fun / PumpSwap.
Ograniczenie: okno to tylko ostatnie transakcje (zwykle dni) - to proba, nie pelna historia; pozycje otwarte nie sa liczone.

  python tools/verify_wallets.py --wallets data/external_wallets.json --out data/external_wallets_verified.json
"""
import argparse
import json
import statistics
import time
import urllib.error
import urllib.request

WSOL = "So11111111111111111111111111111111111111112"
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"


class Rpc:
    def __init__(self, url, rps=4.0):
        self.url, self.gap, self.last = url, 1.0 / rps, 0.0

    def call(self, method, params):
        for attempt in range(5):
            w = self.last + self.gap - time.time()
            if w > 0:
                time.sleep(w)
            self.last = time.time()
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
            req = urllib.request.Request(self.url, body, {"Content-Type": "application/json", "User-Agent": "research-client"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    j = json.loads(r.read())
                if "error" in j:
                    raise ValueError(j["error"])
                return j.get("result")
            except (urllib.error.URLError, ValueError, TimeoutError) as e:
                if attempt == 4:
                    print(f"  RPC {method}: {e}")
                    return None
                time.sleep(2 * (attempt + 1))


def tx_flows(tx, wallet):
    """-> (zmiana SOL portfela wraz z wSOL, {mint: zmiana tokena}, dotyka pump.fun) albo None."""
    if not tx or (tx.get("meta") or {}).get("err"):
        return None
    meta, msg = tx["meta"], tx["transaction"]["message"]
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in msg["accountKeys"]]
    keys += (meta.get("loadedAddresses") or {}).get("writable", []) + (meta.get("loadedAddresses") or {}).get("readonly", [])
    if wallet not in keys:
        return None
    i = keys.index(wallet)
    sol = (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9
    tok = {}
    for arr, sign in ((meta.get("postTokenBalances"), 1), (meta.get("preTokenBalances"), -1)):
        for b in arr or []:
            if b.get("owner") == wallet:
                tok[b["mint"]] = tok.get(b["mint"], 0.0) + sign * float(b["uiTokenAmount"].get("uiAmount") or 0)
    sol += tok.pop(WSOL, 0.0)
    logs = "\n".join(meta.get("logMessages") or [])
    return sol, {m: v for m, v in tok.items() if abs(v) > 0}, (PUMP in logs or PUMP_AMM in logs)


def positions(flows):
    """flows: [(ts, sol, {mint: d}, pump)] rosnaco w czasie -> statystyki pozycji (tylko tx z jedna moneta)."""
    pos = {}
    for ts, sol, tok, _p in flows:
        if len(tok) != 1:
            continue
        (m, d), = tok.items()
        p = pos.setdefault(m, {"bought": 0.0, "sold": 0.0, "spent": 0.0, "got": 0.0, "t_buy": None, "t_sell": None})
        if d > 0:
            p["bought"] += d
            p["spent"] += max(-sol, 0.0)
            p["t_buy"] = p["t_buy"] or ts
        else:
            p["sold"] += -d
            p["got"] += max(sol, 0.0)
            p["t_sell"] = ts
    closed = [p for p in pos.values() if p["bought"] > 0 and p["sold"] >= 0.9 * p["bought"] and p["spent"] > 0]
    pnl = [p["got"] - p["spent"] for p in closed]
    holds = [p["t_sell"] - p["t_buy"] for p in closed if p["t_buy"] and p["t_sell"]]
    return {"positions": len(pos), "closed": len(closed), "realized_sol": round(sum(pnl), 3),
            "win_rate": round(sum(1 for x in pnl if x > 0) / len(pnl), 3) if pnl else None,
            "median_hold_s": int(statistics.median(holds)) if holds else None,
            "best_sol": round(max(pnl), 3) if pnl else None, "worst_sol": round(min(pnl), 3) if pnl else None,
            "spent_sol": round(sum(p["spent"] for p in closed), 3)}


def verify(rpc, wallet, n_tx, max_pages=5):
    sigs, before = [], None
    for _ in range(max_pages):  # nieudane tx (np. masowe proby snajperow) zasmiecaja historie - stronicujemy po udane
        p = {"limit": 1000, **({"before": before} if before else {})}
        page = rpc.call("getSignaturesForAddress", [wallet, p]) or []
        sigs += page
        if len(page) < 1000 or sum(1 for x in sigs if not x.get("err")) >= n_tx:
            break
        before = page[-1]["signature"]
    ok = [s for s in sigs if not s.get("err")]
    out = {"wallet": wallet, "sigs": len(sigs), "ok_sigs": len(ok), "err_share": round(1 - len(ok) / len(sigs), 3) if sigs else None,
           "last_ts": ok[0].get("blockTime") if ok else None}
    if len(ok) >= 2 and ok[0].get("blockTime") and ok[-1].get("blockTime"):
        span_d = max((ok[0]["blockTime"] - ok[-1]["blockTime"]) / 86400, 1 / 24)
        out["span_days"], out["tx_per_day"] = round(span_d, 2), round(len(ok) / span_d, 1)
    flows = []
    for s in ok[:n_tx]:
        tx = rpc.call("getTransaction", [s["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])
        f = tx_flows(tx, wallet)
        if f:
            flows.append((s.get("blockTime") or 0, *f))
    flows.sort(key=lambda x: x[0])
    out["tx_read"] = len(flows)
    out["pump_share"] = round(sum(1 for f in flows if f[3]) / len(flows), 2) if flows else None
    if flows:
        out["window_h"] = round((flows[-1][0] - flows[0][0]) / 3600, 1)
    out.update(positions(flows))
    return out


def verdict(v, now):
    if not v.get("ok_sigs"):
        return "brak udanych transakcji"
    if v.get("last_ts") and now - v["last_ts"] > 7 * 86400:
        return "nieaktywny > 7 dni"
    if (v.get("tx_per_day") or 0) > 2000:
        return "bot (bardzo wysokie tempo)"
    if (v.get("closed") or 0) < 5:
        return "za malo zamknietych pozycji w oknie"
    if v["realized_sol"] > 0 and (v["win_rate"] or 0) >= 0.4:
        return "potwierdzony zysk w oknie"
    return "brak zysku w oknie"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--wallets", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--rpc", default="https://solana-rpc.publicnode.com")
    ap.add_argument("--tx", type=int, default=80, help="ile ostatnich udanych transakcji czytac na portfel")
    ap.add_argument("--rps", type=float, default=4.0)
    ap.add_argument("--all", action="store_true", help="sprawdz wszystkie od nowa")
    a = ap.parse_args()
    src = json.load(open(a.wallets, encoding="utf-8"))
    rpc, now, res = Rpc(a.rpc, a.rps), time.time(), []
    try:  # juz sprawdzone portfele zostawiamy (dopisujemy tylko nowe), chyba ze --all
        old = {} if a.all else {v["wallet"]: v for v in json.load(open(a.out, encoding="utf-8"))["results"]}
    except (OSError, ValueError, KeyError):
        old = {}
    for i, w in enumerate(src["wallets"]):
        if w["address"] in old:
            res.append({**old[w["address"]], "label": w.get("label"), "sources": w.get("sources")})
            continue
        v = verify(rpc, w["address"], a.tx)
        v.update(label=w.get("label"), sources=w.get("sources"), verdict=verdict(v, now), checked_at=int(now))
        res.append(v)
        print(f"{i + 1}/{len(src['wallets'])} {w.get('label')}: {v['verdict']} | zamkn. {v.get('closed')} wynik {v.get('realized_sol')} SOL "
              f"trafn. {v.get('win_rate')} tx/d {v.get('tx_per_day')} pump {v.get('pump_share')}", flush=True)
    json.dump({"checked_at": int(now), "rpc": a.rpc, "tx_per_wallet": a.tx, "results": res}, open(a.out, "w", encoding="utf-8"), indent=1)


if __name__ == "__main__":
    main()
