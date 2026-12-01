"""
Forensics monitor (READ-ONLY, tylko obserwacja, bez transakcji).

Dwa detektory, wynik w forensics_summary.json (dla dashboardu /forensics.html) + alerts_forensics.jsonl (+ opcjonalnie Telegram):

1. USTAWIONY LAUNCH (pump.fun) - kazdy nowy coin (create podpisany przez mint authority pump.fun):
   * etap 1 (1 zapytanie): ile transakcji minta wpadlo w tym samym slocie co create (bundel),
   * etap 2 (tylko gdy bundel): kto kupil w slocie create i jaki % podazy, czy w kolejnych slotach portfele bundla
     rozeslaly tokeny na nowe adresy (ukrywanie koncentracji),
   * etap 3 (tylko gdy bundel >= --fund-check-pct): kto zasilil tworce i portfele bundla - tworca, wspolny fundator,
     hub (gielda/bridge), swiezosc portfeli.
   Ocena punktowa -> alert USTAWIONY LAUNCH przy >= --alert-score.

2. WYBICIE MARTWEGO TOKENA - co --revival-interval s lista trending pools z GeckoTerminal; alert, gdy pula ma > --dead-hours h,
   w ostatniej godzinie cena wzrosla >= --revival-pct %, a wczesniej przez kilka godzin obrot byl prawie zerowy.

  python tools/forensics_monitor.py --dir paper_trading
"""
import argparse
import calendar
import json
import os
import statistics
import sys
import time
import urllib.request
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.operator_tracker import Alerts, Rpc, log  # noqa: E402

DEFAULT_RPC = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
MINT_AUTHORITY = "TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM"  # podpisuje kazdy create na pump.fun
WSOL = "So11111111111111111111111111111111111111112"
SUPPLY = 1e9                 # podaz tokena pump.fun (ui)
GECKO = "https://api.geckoterminal.com/api/v2"
DISPERSAL_MIN_RECIPIENTS = 3  # tyle nowych odbiorcow w jednej tx portfela bundla = rozsylanie
DISPERSAL_SLOTS = 5           # rozsylanie liczymy w tylu slotach po create
HUB_TX_PER_DAY = 1000         # >= tyle tx w < 24 h = hub (gielda / bridge / bot)
FRESH_H = 48                  # portfel mlodszy niz tyle godzin = swiezy
MIN_FUND_SOL = 0.05
LAUNCHES_KEPT = 600            # ostatnie launche w podsumowaniu (ok. 20 min przy ~30/min) - kandydaci dla recznego papieru


# ---------------------------------------------------------------- analiza transakcji (czyste funkcje, testowane)
def keys_of(tx):
    return [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]


def logs_of(tx):
    return "\n".join((tx.get("meta") or {}).get("logMessages") or [])


def token_deltas(tx, mint):
    """{owner: zmiana salda tokena (ui)} w transakcji."""
    d = {}
    meta = tx.get("meta") or {}
    for arr, sign in ((meta.get("postTokenBalances"), 1), (meta.get("preTokenBalances"), -1)):
        for b in arr or []:
            if b.get("mint") == mint and b.get("owner"):
                d[b["owner"]] = d.get(b["owner"], 0.0) + sign * float(b["uiTokenAmount"].get("uiAmount") or 0)
    return d


def parse_create(tx):
    """-> {mint, creator, slot, ts, dev_pct, curve} albo None, gdy to nie jest create pump.fun."""
    if not tx or (tx.get("meta") or {}).get("err"):
        return None
    lg = logs_of(tx)
    if "Instruction: Create" not in lg or PUMP_PROGRAM not in lg:
        return None
    keys = keys_of(tx)
    mints = {b["mint"] for b in (tx["meta"].get("postTokenBalances") or []) if b.get("mint") != WSOL}
    mint = next((m for m in mints if m.endswith("pump")), None) or next(iter(mints), None)
    if not mint:
        return None
    d = token_deltas(tx, mint)
    creator = keys[0]
    curve = max((o for o in d if o != creator), key=lambda o: d[o], default=None)
    return {"mint": mint, "creator": creator, "slot": tx.get("slot"), "ts": tx.get("blockTime"),
            "dev_pct": round(100 * max(d.get(creator, 0.0), 0) / SUPPLY, 2), "curve": curve}


def analyze_early(launch, txs):
    """Bundel w slocie create i rozsylanie tokenow w kolejnych slotach.
    txs: transakcje minta (bez create), najstarsze pierwsze. Zwraca slownik z wynikami."""
    mint, creator, slot0, curve = launch["mint"], launch["creator"], launch["slot"], launch.get("curve")
    skip = {creator, curve}
    bundle = {}                     # portfel -> % podazy kupiony w slocie create
    co_signed = 0                   # tx w slocie create podpisane przez > 1 portfel (jedna tx, wiele kupujacych)
    dispersed_from, recipients, dispersed = set(), set(), 0.0
    for tx in txs:
        if not tx or (tx.get("meta") or {}).get("err"):
            continue
        d = token_deltas(tx, mint)
        signer = keys_of(tx)[0]
        if tx.get("slot") == slot0:
            buyers = [o for o, v in d.items() if v > 0 and o not in skip]
            if len(buyers) > 1:
                co_signed += 1
            for o in buyers:
                bundle[o] = bundle.get(o, 0.0) + 100 * d[o] / SUPPLY
            continue
        if slot0 is not None and tx.get("slot", 0) - slot0 > DISPERSAL_SLOTS:
            continue
        lg = logs_of(tx)
        if "Instruction: Buy" in lg or "Instruction: Sell" in lg:
            continue  # handel na krzywej, nie przelew
        src = [o for o, v in d.items() if v < 0 and o in bundle]
        dst = [o for o, v in d.items() if v > 0 and o not in skip and o not in bundle]
        if src and len(dst) >= DISPERSAL_MIN_RECIPIENTS:
            dispersed_from.update(src)
            recipients.update(dst)
            dispersed += sum(d[o] for o in dst) * 100 / SUPPLY
    return {"bundle_wallets": sorted(bundle, key=lambda o: -bundle[o]),
            "bundle_pct": round(sum(bundle.values()), 2), "bundle_n": len(bundle), "co_signed_tx": co_signed,
            "dispersal_from_n": len(dispersed_from), "dispersal_recipients_n": len(recipients),
            "dispersed_pct": round(dispersed, 2)}


def first_funder(sigs, txs_oldest, addr):
    """Pierwszy przelew >= MIN_FUND_SOL do addr. sigs: podpisy (najnowsze pierwsze), txs_oldest: najstarsze tx."""
    for tx in txs_oldest:
        if not tx or (tx.get("meta") or {}).get("err"):
            continue
        keys = keys_of(tx)
        if addr not in keys:
            continue
        i = keys.index(addr)
        delta = (tx["meta"]["postBalances"][i] - tx["meta"]["preBalances"][i]) / 1e9
        if delta < MIN_FUND_SOL:
            continue
        src = None
        for ins in tx["transaction"]["message"]["instructions"] + [
                x for g in (tx["meta"].get("innerInstructions") or []) for x in g.get("instructions", [])]:
            p = ins.get("parsed")
            if isinstance(p, dict) and p.get("type") == "transfer" and p.get("info", {}).get("destination") == addr:
                src = p["info"].get("source")
                break
        src = src or keys[0]
        if src != addr:
            return {"funder": src, "sol": round(delta, 3), "ts": tx.get("blockTime")}
    return None


def score_launch(early, funding):
    """Punkty i powody. funding: {'funded_by_creator', 'shared_funder_n', 'fresh_n', 'hub_n'} albo None."""
    pts, why = 0, []
    b = early["bundle_pct"]
    if b >= 30:
        pts += 5
        why.append(f"bundel {b:.0f}% podazy w slocie create")
    elif b >= 15:
        pts += 3
        why.append(f"bundel {b:.0f}% podazy w slocie create")
    if early["co_signed_tx"]:
        pts += 1
        why.append(f"{early['co_signed_tx']} tx z wieloma kupujacymi naraz")
    if early["dispersal_recipients_n"] >= DISPERSAL_MIN_RECIPIENTS:
        pts += 4
        why.append(f"rozeslanie {early['dispersed_pct']:.0f}% na {early['dispersal_recipients_n']} nowych adresow")
    if funding:
        if funding["funded_by_creator"] >= 2:
            pts += 3
            why.append(f"{funding['funded_by_creator']} portfele bundla zasilil tworca")
        if funding["shared_funder_n"] >= 2:
            pts += 2
            why.append(f"wspolny fundator dla {funding['shared_funder_n']} portfeli")
        if funding["fresh_n"] >= 3:
            pts += 1
            why.append(f"{funding['fresh_n']} swiezych portfeli (< {FRESH_H} h)")
    return pts, why


def is_revival(pool_age_h, change_h1_pct, hourly_vol_before, dead_hours, revival_pct, dead_vol_usd):
    """Wybicie martwego tokena: stara pula, duzy wzrost w 1 h, wczesniej (mediana godzinowa) prawie zerowy obrot."""
    if pool_age_h < dead_hours or change_h1_pct < revival_pct or len(hourly_vol_before) < 3:
        return False
    return statistics.median(hourly_vol_before) <= dead_vol_usd


# ---------------------------------------------------------------- usluga
class Forensics:
    def __init__(self, d, rpc, alerts, a):
        self.dir, self.rpc, self.alerts, self.a = d, rpc, alerts, a
        self.state_path = d / "forensics_state.json"
        self.st = {"last_sig": None, "counts": {"scanned": 0, "bundle": 0, "deep": 0, "flagged": 0, "revivals": 0},
                   "launches": [], "revivals": [], "seen_pools": {}}
        if self.state_path.exists():
            self.st.update(json.loads(self.state_path.read_text(encoding="utf-8")))
        self.queue = deque()
        self.hub_cache, self.last_revival_check = {}, 0.0

    # --- zapis
    def save(self):
        self.state_path.write_text(json.dumps(self.st), encoding="utf-8")
        a = self.a
        summ = {"updated_at_ms": int(time.time() * 1000),
                "rule": {"window_s": a.window, "alert_score": a.alert_score, "fund_check_pct": a.fund_check_pct,
                         "dead_hours": a.dead_hours, "revival_pct": a.revival_pct, "dead_vol_usd": a.dead_vol_usd},
                "counts": self.st["counts"], "queue": len(self.queue),
                "launches": self.st["launches"][:LAUNCHES_KEPT], "revivals": self.st["revivals"][:100],
                "alerts": self.alerts.recent[:60]}
        p = self.dir / "forensics_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps(summ), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)

    # --- etap 0: nowe create
    def poll_creates(self):
        p = {"limit": 200}
        if self.st["last_sig"]:
            p["until"] = self.st["last_sig"]
        sigs = self.rpc.call("getSignaturesForAddress", [MINT_AUTHORITY, p]) or []
        if not sigs:
            return
        first_run = self.st["last_sig"] is None
        self.st["last_sig"] = sigs[0]["signature"]
        if first_run:  # nie nadrabiamy historii po starcie
            return
        for s in reversed(sigs):
            if not s.get("err"):
                self.queue.append((s["signature"], time.time()))
        while len(self.queue) > self.a.max_queue:  # nie nadazamy - porzucamy najstarsze
            self.queue.popleft()

    # --- etapy 1-3
    def process_queue(self, budget_s):
        t_end = time.time() + budget_s
        while self.queue and time.time() < t_end:
            sig, seen = self.queue[0]
            if time.time() - seen < self.a.window:
                return
            self.queue.popleft()
            try:
                self.analyze(sig)
            except Exception as e:  # noqa: BLE001
                log(f"blad analizy {sig[:10]}..: {type(e).__name__}: {e}")

    def analyze(self, sig):
        launch = parse_create(self.rpc.tx(sig))
        if not launch:
            return
        c = self.st["counts"]
        c["scanned"] += 1
        msigs = self.rpc.call("getSignaturesForAddress", [launch["mint"], {"limit": 1000}]) or []
        oldest = [s for s in reversed(msigs) if not s.get("err") and s["signature"] != sig]
        in_slot = [s for s in oldest if s.get("slot") == launch["slot"]]
        if len(in_slot) < self.a.min_slot_tx:
            # brak bundla - koniec (1 zapytanie na token); zapis do listy kandydatow dla trybu recznego papieru
            rec = {**launch, "bundle_pct": 0.0, "bundle_n": 0, "co_signed_tx": 0, "dispersal_from_n": 0,
                   "dispersal_recipients_n": 0, "dispersed_pct": 0.0, "bundle_wallets": [], "funding": None,
                   "score": 0, "why": [], "checked_ts": int(time.time())}
            self.st["launches"] = ([rec] + self.st["launches"])[:LAUNCHES_KEPT]
            return
        c["bundle"] += 1
        early_sigs = [s for s in oldest if s.get("slot", 0) - launch["slot"] <= DISPERSAL_SLOTS][:self.a.early_tx]
        txs = [self.rpc.tx(s["signature"]) for s in early_sigs]
        early = analyze_early(launch, txs)
        funding = None
        if early["bundle_pct"] >= self.a.fund_check_pct:
            c["deep"] += 1
            funding = self.funding(launch["creator"], early["bundle_wallets"][:self.a.fund_wallets])
        pts, why = score_launch(early, funding)
        rec = {**launch, **{k: v for k, v in early.items() if k != "bundle_wallets"},
               "bundle_wallets": early["bundle_wallets"][:12], "funding": funding, "score": pts, "why": why,
               "checked_ts": int(time.time())}
        self.st["launches"] = ([rec] + self.st["launches"])[:LAUNCHES_KEPT]
        if pts >= self.a.alert_score:
            c["flagged"] += 1
            self.alerts.send("USTAWIONY LAUNCH", f"{launch['mint']} wynik {pts}: {'; '.join(why)}  "
                             f"https://pump.fun/coin/{launch['mint']}", mint=launch["mint"], score=pts)

    def wallet_profile(self, addr):
        sigs = self.rpc.call("getSignaturesForAddress", [addr, {"limit": 1000}]) or []
        prof = {"tx": len(sigs), "age_h": None, "funder": None}
        if not sigs or len(sigs) >= 1000:
            return prof  # stary/aktywny portfel - historii nie przeszukujemy
        prof["age_h"] = round((time.time() - (sigs[-1].get("blockTime") or time.time())) / 3600, 1)
        txs = [self.rpc.tx(s["signature"]) for s in list(reversed(sigs))[:4]]
        prof["funder"] = first_funder(sigs, txs, addr)
        return prof

    def is_hub(self, addr):
        if addr not in self.hub_cache:
            r = self.rpc.call("getSignaturesForAddress", [addr, {"limit": 1000}]) or []
            self.hub_cache[addr] = len(r) >= HUB_TX_PER_DAY and (r[0].get("blockTime", 0) - r[-1].get("blockTime", 0)) < 86400
        return self.hub_cache[addr]

    def funding(self, creator, wallets):
        profs = {w: self.wallet_profile(w) for w in [creator] + wallets}
        funders = {}
        for w, p in profs.items():
            f = (p.get("funder") or {}).get("funder")
            if f and w != creator:
                funders.setdefault(f, []).append(w)
        creator_funder = (profs[creator].get("funder") or {}).get("funder")
        shared = max((len(v) for f, v in funders.items() if not self.is_hub(f)), default=0)
        return {"creator_funder": creator_funder,
                "creator_funder_hub": bool(creator_funder) and self.is_hub(creator_funder),
                "creator_age_h": profs[creator]["age_h"],
                "funded_by_creator": len(funders.get(creator, [])),
                "shared_funder_n": shared if shared >= 2 else 0,
                "fresh_n": sum(1 for w in wallets if (profs[w]["age_h"] or 1e9) < FRESH_H),
                "wallets": [{"wallet": w, "age_h": profs[w]["age_h"], "tx": profs[w]["tx"],
                             "funder": (profs[w].get("funder") or {}).get("funder"),
                             "sol": (profs[w].get("funder") or {}).get("sol")} for w in wallets]}

    # --- wybicia martwych tokenow
    @staticmethod
    def gecko(path):
        try:
            req = urllib.request.Request(GECKO + path, headers={"accept": "application/json", "User-Agent": "research-client"})
            return json.load(urllib.request.urlopen(req, timeout=20))
        except Exception:  # noqa: BLE001
            return None

    def check_revivals(self):
        if time.time() - self.last_revival_check < self.a.revival_interval:
            return
        self.last_revival_check = time.time()
        a, now = self.a, time.time()
        for page in (1, 2):
            j = self.gecko(f"/networks/solana/trending_pools?duration=1h&page={page}") or {}
            for p in j.get("data") or []:
                at = p.get("attributes") or {}
                pool = at.get("address")
                try:
                    created = calendar.timegm(time.strptime(at["pool_created_at"][:19], "%Y-%m-%dT%H:%M:%S"))
                    ch1 = float((at.get("price_change_percentage") or {}).get("h1") or 0)
                except (KeyError, TypeError, ValueError):
                    continue
                age_h = (now - created) / 3600
                if not pool or age_h < a.dead_hours or ch1 < a.revival_pct:
                    continue
                if now - self.st["seen_pools"].get(pool, 0) < 6 * 3600:
                    continue
                time.sleep(2.2)  # limit GeckoTerminal ~30/min
                o = self.gecko(f"/networks/solana/pools/{pool}/ohlcv/hour?aggregate=1&limit=30&currency=usd") or {}
                rows = sorted((o.get("data") or {}).get("attributes", {}).get("ohlcv_list") or [], key=lambda r: r[0])
                before = [r[5] for r in rows[:-2]][-24:]
                if not is_revival(age_h, ch1, before, a.dead_hours, a.revival_pct, a.dead_vol_usd):
                    continue
                self.st["seen_pools"][pool] = now
                base = ((p.get("relationships") or {}).get("base_token") or {}).get("data", {}).get("id", "")
                mint = base.split("_", 1)[-1] if base else None
                rec = {"ts": int(now), "pool": pool, "mint": mint, "name": (at.get("name") or "").split(" / ")[0],
                       "dex": ((p.get("relationships") or {}).get("dex") or {}).get("data", {}).get("id"),
                       "age_h": round(age_h, 1), "change_h1": ch1, "mc_usd": float(at.get("market_cap_usd") or at.get("fdv_usd") or 0),
                       "vol_h1": float((at.get("volume_usd") or {}).get("h1") or 0),
                       "dead_median_vol": round(statistics.median(before), 1)}
                self.st["revivals"] = ([rec] + self.st["revivals"])[:200]
                self.st["counts"]["revivals"] += 1
                self.alerts.send("WYBICIE MARTWEGO", f"{at.get('name')} pula {age_h / 24:.1f} dnia, +{ch1:.0f}% w 1 h, "
                                 f"wczesniej mediana obrotu ${rec['dead_median_vol']}/h  "
                                 + (f"https://pump.fun/coin/{mint}" if mint else ""), mint=mint, pool=pool)
            time.sleep(2.2)
        # porzadek: zapominamy pule sprzed 2 dni
        self.st["seen_pools"] = {k: v for k, v in self.st["seen_pools"].items() if now - v < 2 * 86400}

    def run(self):
        while True:
            try:
                self.poll_creates()
                self.process_queue(self.a.interval * 4)
                self.check_revivals()
                self.save()
            except Exception as e:  # noqa: BLE001
                log(f"blad cyklu: {type(e).__name__}: {e}")
            time.sleep(self.a.interval)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("V2_2_PAPER_DIR", str(ROOT / "paper_trading")))
    ap.add_argument("--rpc", default=DEFAULT_RPC)
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--window", type=int, default=20, help="ile s po create czekac przed analiza")
    ap.add_argument("--min-slot-tx", type=int, default=2, help="min. tx minta w slocie create, by uznac za bundel")
    ap.add_argument("--early-tx", type=int, default=30, help="ile najstarszych tx minta analizowac")
    ap.add_argument("--fund-check-pct", type=float, default=10.0, help="sprawdzaj fundatorow, gdy bundel >= tyle %%")
    ap.add_argument("--fund-wallets", type=int, default=8)
    ap.add_argument("--alert-score", type=int, default=6)
    ap.add_argument("--max-queue", type=int, default=300)
    ap.add_argument("--revival-interval", type=int, default=180)
    ap.add_argument("--dead-hours", type=float, default=12.0)
    ap.add_argument("--revival-pct", type=float, default=300.0)
    ap.add_argument("--dead-vol-usd", type=float, default=200.0)
    a = ap.parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    f = Forensics(d, Rpc(a.rpc), Alerts(d / "alerts_forensics.jsonl"), a)
    log(f"start forensics: RPC {a.rpc}, okno {a.window}s, alert >= {a.alert_score} pkt, wybicia co {a.revival_interval}s")
    f.run()


if __name__ == "__main__":
    main()
