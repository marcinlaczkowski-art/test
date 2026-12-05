"""
Zapis przebiegow do badan (tylko odczyt, bez transakcji): decyzje botow + ceny wykonania + dzienna paczka do pobrania.

  {dir}/research/paths/RRRR-MM-DD/decisions.jsonl - co --interval s z *_summary.json botow (BOTS):
        eval  - ocena monety na liscie obserwowanych (kupuje / dlaczego nie) - zapis przy kazdej zmianie,
        entry - nowa pozycja strategii (czas, cena, powod, dane wejscia), exit - zamknieta pozycja (wynik, powod, czas trzymania)
  {dir}/research/paths/RRRR-MM-DD/quotes.jsonl    - ceny wykonania z Jupitera dla monet z decyzji (do --follow-s po pierwszej
        decyzji): ile tokenow za $stake (kupno) i ile SOL za te tokeny (sprzedaz) - z wplywem na cene i oplatami pul.
        Co --quote-every-s s przez pierwsze 30 min, potem co --quote-every-late-s s; lacznie najwyzej --quote-rps zapytan/s.
        Bez klucza (lite-api, wspolny limit z botami): co 60 s / 5 min, 0,3/s; z JUP_API_KEY w .env: co 10 s / 30 s, do 4/s (mniej przy odmowach).
  {dir}/export/RRRR-MM-DD.tar.gz + export/index.json - po --pack-hour UTC paczka poprzedniego dnia: paths/, migrations/,
        migrations_late/ (tasmy transakcji z tools/recorder.py) i ticks/ (ceny ze strumienia tools/price_stream.py);
        trzymane --keep-export-days dni. Strona: /live/export/index.json.
Przebieg ceny calej monety (spot) jest w tasmach recorder.py (do 2,5 h po migracji), ceny wykonania - tutaj.

  python tools/path_recorder.py --dir paper_trading
"""
import argparse
import json
import os
import shutil
import sys
import tarfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import log  # noqa: E402
from tools.live_exec import WSOL, Executor  # noqa: E402

BOTS = ("livepart", "realpaper", "realpaper2", "realpaper3", "realhub", "realpump", "reallate", "real2min", "v3sim", "v3sim2", "v3sim50", "curvesim", "curve98", "curve99", "curve94")
SOL_PREFIX = "solana"
LAMPORTS = 10 ** 9
EARLY_S = 1800


def day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(max(0, ts)))


class PathRecorder:
    def __init__(self, d, a, executor=None, clock=time.time):
        self.dir, self.a, self.clock = d, a, clock
        self.ex = executor or Executor.from_args(a, {})
        self.state_path = d / "pathrec_state.json"
        self.st = {"seen": {}, "evals": {}, "tracked": {}, "packed": []}
        try:
            self.st.update(json.loads(self.state_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        self.budget, self.budget_ts, self.pause_until, self.fails = 0.0, clock(), 0.0, 0
        self.rate = a.quote_rps  # dopasowywane do limitu konta Jupitera: odmowa (429) -> wolniej, sukces -> powoli szybciej
        self.stats = {"events": 0, "quotes": 0, "quote_fail": 0}

    # --- zapis
    def write(self, name, rows, now):
        if not rows:
            return
        p = self.dir / "research" / "paths" / day(now) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def track(self, mint, symbol, now, bot):
        t = self.st["tracked"].setdefault(mint, {"first": now, "symbol": symbol, "last_q": 0.0, "bots": []})
        if bot not in t["bots"]:
            t["bots"].append(bot)

    # --- decyzje
    def scan(self, now):
        rows = []
        for bot in BOTS:
            try:
                s = json.loads((self.dir / f"{bot}_summary.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for w in s.get("watch") or []:
                m = w.get("mint")
                if not m:
                    continue
                sig = json.dumps([bool(w.get("buy")), w.get("why_not") or []], ensure_ascii=False)
                k = f"{bot}|{m}"
                if self.st["evals"].get(k, [None])[0] == sig:
                    self.st["evals"][k][1] = now
                    continue
                self.st["evals"][k] = [sig, now]
                rows.append({"ts": round(now, 1), "kind": "eval", "bot": bot, "mint": m, "symbol": w.get("symbol"), "buy": bool(w.get("buy")),
                             "why_not": w.get("why_not") or [], "grad_min": w.get("grad_min"), "age_h": w.get("age_h"), "mc": w.get("mc"),
                             "holders": w.get("holders"), "liq": w.get("liq"), "momentum": w.get("momentum")})
                if str(w.get("chain", "solana")).startswith(SOL_PREFIX):
                    self.track(m, w.get("symbol"), now, bot)
            for st in s.get("strategies") or []:
                key = st.get("key")
                for p in st.get("open") or []:
                    k = f"{bot}|{key}|{p['mint']}|{p.get('entry_ts')}"
                    if k not in self.st["seen"]:
                        self.st["seen"][k] = now
                        rows.append({"ts": round(now, 1), "kind": "entry", "bot": bot, "strategy": key, "mint": p["mint"], "symbol": p.get("symbol"),
                                     "entry_ts": p.get("entry_ts"), "entry": p.get("entry"), "stake": p.get("stake"), "why": p.get("why"),
                                     "feat": p.get("feat"), "group": (p.get("live") or {}).get("group"), "sol_in": (p.get("live") or {}).get("sol_in")})
                        if str(p.get("chain", "solana")).startswith(SOL_PREFIX):
                            self.track(p["mint"], p.get("symbol"), now, bot)
                for c in st.get("closed") or []:
                    k = f"{bot}|{key}|{c['mint']}|{c.get('entry_ts')}|x"
                    if k in self.st["seen"]:
                        continue
                    self.st["seen"][k] = now
                    lv = c.get("live") or {}
                    if lv.get("cancelled"):
                        continue
                    rows.append({"ts": round(now, 1), "kind": "exit", "bot": bot, "strategy": key, "mint": c["mint"], "symbol": c.get("symbol"),
                                 "entry_ts": c.get("entry_ts"), "exit_ts": c.get("exit_ts"), "entry": c.get("entry"), "exit": c.get("exit"),
                                 "max": c.get("max"), "min": c.get("min"), "result": c.get("result"), "reason": c.get("reason"), "why": c.get("why"),
                                 "pnl_usd": lv.get("pnl_usd"), "group": lv.get("group"), "fills": lv.get("fills")})
        self.write("decisions.jsonl", rows, now)
        self.stats["events"] += len(rows)

    # --- ceny wykonania
    def quotes(self, now):
        self.budget = min(self.budget + (now - self.budget_ts) * self.rate, max(4.0, 2 * self.rate * self.a.interval))
        self.budget_ts = now
        if now < self.pause_until:
            return
        due = []
        for m, t in self.st["tracked"].items():
            age = now - t["first"]
            if age > self.a.follow_s:
                continue
            every = self.a.quote_every_s if age < EARLY_S else self.a.quote_every_late_s
            if now - t["last_q"] >= every:
                due.append((t["last_q"], m))
        rows = []
        su = self.ex.sol_usd() or 72.0
        lam = int(self.a.stake / su * LAMPORTS)
        for _, m in sorted(due):
            if self.budget < 2:  # kupno + sprzedaz
                break
            self.budget -= 2
            t = self.st["tracked"][m]
            t["last_q"] = now
            buy = self.ex.quote(WSOL, m, lam)
            sell = self.ex.quote(m, WSOL, int(buy["outAmount"])) if buy else None
            if not buy:
                self.stats["quote_fail"] += 1
                if getattr(self.ex, "transient", False):  # odmowa (limit) - wolniej i bez zapisu pustej wyceny
                    self.stats["limited"] = self.stats.get("limited", 0) + 1
                    self.rate = max(0.2, self.rate * 0.7)
                    t["last_q"] = now - self.a.quote_every_s + 5
                    self.fails += 1
                    if self.fails >= 5:
                        self.pause_until, self.fails = now + 30, 0
                        break
                    continue
            else:
                self.fails = 0
                self.rate = min(self.a.quote_rps, self.rate * 1.03 + 0.01)
            self.stats["quotes"] += 1
            rows.append({"ts": round(now, 1), "mint": m, "symbol": t.get("symbol"), "age_s": round(now - t["first"]), "sol_usd": su,
                         "sol_in": lam, "tokens": int(buy["outAmount"]) if buy else None,
                         "buy_impact": float(buy.get("priceImpactPct") or 0) if buy else None,
                         "sol_out": int(sell["outAmount"]) if sell else (0 if buy else None),
                         "sell_impact": float(sell.get("priceImpactPct") or 0) if sell else None,
                         "route": "+".join(r.get("swapInfo", {}).get("label", "?") for r in (sell or buy or {}).get("routePlan") or [])[:80] or None})
        self.write("quotes.jsonl", rows, now)

    # --- paczka dzienna
    def pack(self, now):
        if time.gmtime(now).tm_hour < self.a.pack_hour:
            return
        d0 = day(now - 86400)
        if d0 in self.st["packed"]:
            return
        out = self.dir / "export" / f"{d0}.tar.gz"
        out.parent.mkdir(parents=True, exist_ok=True)
        parts = [(self.dir / "research" / sub / d0, f"{sub}/{d0}") for sub in ("paths", "migrations", "migrations_late")]
        parts.append((self.dir / "ticks" / d0, f"ticks/{d0}"))
        if not any(src.exists() for src, _ in parts):  # brak danych z tego dnia (np. pierwsze uruchomienie) - bez pustej paczki
            self.st["packed"] = (self.st["packed"] + [d0])[-60:]
            return
        tmp = out.with_suffix(".tmp")
        with tarfile.open(tmp, "w:gz") as tf:
            for src, arc in parts:
                if src.exists():
                    tf.add(src, arcname=arc)
        os.replace(tmp, out)
        self.st["packed"] = (self.st["packed"] + [d0])[-60:]
        cutoff = day(now - self.a.keep_export_days * 86400)
        for f in (self.dir / "export").glob("*.tar.gz"):
            if f.name[:10] < cutoff:
                f.unlink(missing_ok=True)
        idx = [{"day": f.name[:10], "file": f.name, "mb": round(f.stat().st_size / 1e6, 1)} for f in sorted((self.dir / "export").glob("*.tar.gz"))]
        (self.dir / "export" / "index.json").write_text(json.dumps({"updated_at": int(now), "files": idx,
                                                                   "contents": "paths/ (decyzje botow, ceny wykonania Jupitera), migrations/ + migrations_late/ "
                                                                               "(tasmy transakcji do 2,5 h po migracji), ticks/ (ceny ze strumienia)"}),
                                                       encoding="utf-8")
        log(f"paczka {out.name}: {out.stat().st_size / 1e6:.1f} MB")

    # --- porzadki i zapis stanu
    def prune(self, now):
        self.st["seen"] = {k: t for k, t in self.st["seen"].items() if now - t < 3 * 86400}
        self.st["evals"] = {k: v for k, v in self.st["evals"].items() if now - v[1] < 6 * 3600}
        self.st["tracked"] = {m: t for m, t in self.st["tracked"].items() if now - t["first"] < self.a.follow_s + 600}
        root = self.dir / "research" / "paths"
        cutoff = day(now - self.a.keep_days * 86400)
        for dd in root.iterdir() if root.exists() else []:
            if dd.is_dir() and dd.name < cutoff:
                shutil.rmtree(dd, ignore_errors=True)

    def save(self, now):
        self.state_path.with_suffix(".tmp").write_text(json.dumps(self.st), encoding="utf-8")
        os.replace(self.state_path.with_suffix(".tmp"), self.state_path)
        p = self.dir / "pathrec_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps({"updated_at_ms": int(now * 1000), **self.stats, "rate_rps": round(self.rate, 2),
                                                     "tracked": sum(1 for t in self.st["tracked"].values() if now - t["first"] < self.a.follow_s)}),
                                         encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)

    def step(self):
        now = self.clock()
        self.scan(now)
        self.quotes(now)
        try:
            self.pack(now)
        except Exception as e:  # noqa: BLE001
            log(f"blad paczki: {type(e).__name__}: {e}")
        self.prune(now)
        self.save(now)

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                log(f"blad zapisu przebiegow: {type(e).__name__}: {e}")
            time.sleep(self.a.interval)


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="paper_trading")
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--follow-s", type=float, default=7200.0, help="ceny wykonania przez tyle s od pierwszej decyzji o monecie")
    paid = bool(os.environ.get("JUP_API_KEY", "").strip())  # z kluczem Jupitera (portal.jup.ag) - wlasny limit, gesciej
    ap.add_argument("--quote-every-s", type=float, default=float(os.environ.get("PATHREC_EVERY_S") or (10 if paid else 60)),
                    help="co ile s wycena monety w pierwszych 30 min")
    ap.add_argument("--quote-every-late-s", type=float, default=float(os.environ.get("PATHREC_EVERY_LATE_S") or (30 if paid else 300)),
                    help="co ile s wycena pozniej")
    ap.add_argument("--quote-rps", type=float, default=float(os.environ.get("PATHREC_QUOTE_RPS") or (4 if paid else 0.3)),
                    help="najwyzej tyle zapytan do Jupitera na sekunde (plan Developer: 10/s na cale konto - ~6/s zostaje dla botow; "
                         "przy odmowach samo zwalnia)")
    ap.add_argument("--stake", type=float, default=5.0)
    ap.add_argument("--pack-hour", type=int, default=3, help="godzina UTC, po ktorej powstaje paczka poprzedniego dnia (po dalszych tasmach)")
    ap.add_argument("--keep-days", type=int, default=30)
    ap.add_argument("--keep-export-days", type=int, default=7)
    ap.add_argument("--rpc-url", default=os.environ.get("SOLANA_RPC") or "https://api.mainnet-beta.solana.com")
    ap.add_argument("--jup-url", default="https://lite-api.jup.ag/swap/v1")
    ap.add_argument("--jup-price-url", default="https://lite-api.jup.ag/price/v3")
    ap.add_argument("--slippage-bps", type=int, default=1000)
    ap.add_argument("--live", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--keypair", default="", help=argparse.SUPPRESS)
    return ap


def main():
    a = parser().parse_args()
    a.live = False
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log("start zapisu przebiegow (decyzje botow, ceny wykonania, paczki dzienne) - tylko odczyt")
    PathRecorder(d, a).run()


if __name__ == "__main__":
    main()
