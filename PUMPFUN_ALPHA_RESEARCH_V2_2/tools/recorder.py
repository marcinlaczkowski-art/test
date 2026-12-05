"""
Nagrywanie danych do badan (tylko odczyt): kazda migracja na Solanie i probka startow monet pump.fun - pelna tasma transakcji
z adresami portfeli, zapisywana godzine po zdarzeniu (wtedy wiadomo juz, co sie stalo z moneta).

  {dir}/research/migrations/RRRR-MM-DD/<mint>.json.gz   - migracja: dane z listy + transakcje od 5 min przed migracja
  {dir}/research/migrations_late/RRRR-MM-DD/<mint>.json.gz - ta sama migracja, dalszy ciag: transakcje od ~55 min do --late-delay-s
                                                           po migracji (przebieg ceny przez 2,5 h - do testow regul wyjscia)
  {dir}/research/launches/RRRR-MM-DD.jsonl              - kazdy start z monitora forensics (cechy z chwili startu)
  {dir}/research/launch_tapes/RRRR-MM-DD/<mint>.json.gz - probka --launch-sample startow: transakcje z krzywej
  {dir}/research/migration_curves/RRRR-MM-DD/<mint>.json.gz - kazda migracja: tasma krzywej od startu (wczesni kupujacy udanych monet)
  {dir}/smart_wallets.json - co --seed-every-s lista smart money z tych tasm (tools/smart_wallets.py)
Dzieki temu kazdy nowy pomysl mozna sprawdzic na dniu, ktorego nie uzylismy do jego wymyslenia (bez dopasowania do przypadku).

  python tools/recorder.py --dir paper_trading
"""
import argparse
import gzip
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, log  # noqa: E402
from tools.live_bot import CachedGet  # noqa: E402

SOL_CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"


def day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(max(0, ts)))


def slim(t):
    return {"ts": t.get("blockTimeMs"), "side": t.get("side"), "venue": t.get("venue"), "pool": (t.get("pool") or {}).get("address"),
            "base": (t.get("baseAmount") or {}).get("raw"), "base_dec": (t.get("baseAmount") or {}).get("decimals"),
            "quote": (t.get("quoteAmount") or {}).get("raw"), "quote_dec": (t.get("quoteAmount") or {}).get("decimals"),
            "quote_mint": (t.get("quote") or {}).get("id"), "usd": t.get("valueUsd"), "px": t.get("priceUsd"),
            "trader": (t.get("trader") or {}).get("address"), "tx": t.get("txId")}


class Recorder:
    def __init__(self, d, a, get=None, clock=time.time):
        self.dir, self.a, self.clock = d, a, clock
        self.get = get or CachedGet()
        self.root = d / "research"
        self.idx_path = self.root / "index.json"
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.idx = json.loads(self.idx_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.idx = {}
        self.idx.setdefault("seen", {})
        self.idx.setdefault("pending", [])

    def tape(self, mint, since_s, max_pages):
        out, cur = [], None
        for _ in range(max_pages):
            # _nofeed: pelna historia z pump.fun (posrednik nie podmienia jej na ostatnie transakcje z uslugi wezla - bez stronicowania)
            j = self.get(f"{PF}/trades/{SOL_CHAIN}/{mint}?limit=100&_nofeed=1" + (f"&cursor={cur}" if cur else ""))
            tr = (j or {}).get("trades") if isinstance(j, dict) else None
            if not tr:
                break
            out += [slim(t) for t in tr]
            cur = j.get("cursor")
            if not cur or tr[-1]["blockTimeMs"] / 1000 < since_s:
                break
        return out

    def write_gz(self, path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path.with_suffix(".tmp"), "wt", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(path.with_suffix(".tmp"), path)

    def schedule(self, kind, key, ts, meta, delay=None):
        if key in self.idx["seen"]:
            return
        self.idx["seen"][key] = int(ts)
        self.idx["pending"].append({"kind": kind, "key": key, "ts": ts, "due": ts + (self.a.delay_s if delay is None else delay), "meta": meta})

    def collect(self):
        now = self.clock()
        j = self.get(f"{PF}/coins/boards/graduated?limit=100")
        for c in (j or {}).get("coins") or [] if isinstance(j, dict) else []:
            t0 = (c.get("graduated_timestamp") or 0) / 1000
            if str(c.get("chain_id", "")).startswith("solana") and t0:
                meta = {k: c.get(k) for k in ("mint", "symbol", "name", "creator", "created_timestamp", "graduated_timestamp", "pump_swap_pool",
                                              "pool_address", "usd_market_cap", "holder_count", "top10_share_bps", "launchpad", "platform",
                                              "program", "twitter", "website")}
                self.schedule("migration", "m:" + c["mint"], t0, meta)
                if self.a.curve_delay_s > 0 and c.get("created_timestamp"):
                    self.schedule("migration_curve", "c:" + c["mint"], t0, meta, self.a.curve_delay_s)
                if self.a.late_delay_s > self.a.delay_s:
                    self.schedule("migration_late", "n:" + c["mint"], t0, meta, self.a.late_delay_s)
        try:
            fs = json.loads((self.dir / "forensics_summary.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            fs = {}
        new = []
        for x in fs.get("launches") or []:
            key = "l:" + x["mint"]
            if key in self.idx["seen"]:
                continue
            new.append(x)
            sample = int(hashlib.sha256(x["mint"].encode()).hexdigest()[:8], 16) / 0xFFFFFFFF < self.a.launch_sample
            if sample:
                self.schedule("launch", key, x["ts"], {k: x.get(k) for k in ("mint", "creator", "curve", "ts", "dev_pct", "bundle_pct", "score")})
            else:
                self.idx["seen"][key] = int(x["ts"])
        if new:
            p = self.root / "launches" / f"{day(now)}.jsonl"
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                for x in new:
                    f.write(json.dumps(x) + "\n")

    def process(self):
        now = self.clock()
        due = [x for x in self.idx["pending"] if x["due"] <= now][: self.a.per_cycle]
        for x in due:
            self.idx["pending"].remove(x)
            mint = x["key"][2:]
            since = x["ts"] + self.a.delay_s - 300 if x["kind"] == "migration_late" else x["ts"] - 300
            pages = self.a.max_pages
            if x["kind"] == "migration_curve":  # od startu monety: wszyscy wczesni kupujacy
                since, pages = (x["meta"].get("created_timestamp") or 0) / 1000 - 60, self.a.curve_max_pages
            try:
                tr = self.tape(mint, since, pages)
                sub = {"migration": "migrations", "migration_late": "migrations_late",
                       "migration_curve": "migration_curves"}.get(x["kind"], "launch_tapes")
                self.write_gz(self.root / sub / day(x["ts"]) / f"{mint}.json.gz", {"meta": x["meta"], "recorded_at": int(now), "trades": tr})
            except Exception as e:  # noqa: BLE001 - jedna moneta nie blokuje reszty (ponowienie najwyzej raz)
                log(f"blad tasmy {mint[:8]}..: {type(e).__name__}: {e}")
                if not x.get("retry"):
                    self.idx["pending"].append({**x, "retry": 1, "due": now + 300})
            self.save()

    def prune(self):
        now = self.clock()
        self.idx["seen"] = {k: t for k, t in self.idx["seen"].items() if now - t < 3 * 86400}
        cutoff = day(now - self.a.keep_days * 86400)
        for sub in ("migrations", "migrations_late", "launch_tapes", "migration_curves"):
            root = self.root / sub
            for dd in root.iterdir() if root.exists() else []:
                if dd.is_dir() and dd.name < cutoff:
                    shutil.rmtree(dd, ignore_errors=True)
        for p in (self.root / "launches").glob("*.jsonl") if (self.root / "launches").exists() else []:
            if p.stem < cutoff:
                p.unlink(missing_ok=True)

    def save(self):
        self.idx_path.with_suffix(".tmp").write_text(json.dumps(self.idx), encoding="utf-8")
        os.replace(self.idx_path.with_suffix(".tmp"), self.idx_path)

    def rebuild_seed(self):
        """Co --seed-every-s: czarna lista ze zrzutow w nagranych migracjach + ustawionych startow (forensics) ->
        {dir}/wallet_memory_seed_live.json (Bot V3 dociaga ja co godzine) i {dir}/dump_wallets.json (szczegoly)."""
        now = self.clock()
        if now - self.idx.get("seed_ts", 0) < self.a.seed_every_s:
            return
        self.idx["seed_ts"] = now
        self.save()  # zapis przed budowa: gdyby proces padl (pamiec), nie powtarzamy budowy przy kazdym restarcie
        from tools.build_wallet_seed import add_forensics, build
        files = [str(p) for p in (self.root / "migrations").rglob("*.json.gz")]
        seed, det, dumps = build(files)
        launches = {}
        for p in sorted((self.root / "launches").glob("*.jsonl"))[-getattr(self.a, "seed_days", 7):]:
            with p.open(encoding="utf-8") as f:  # strumieniowo - plik dnia moze miec setki tys. wierszy
                for line in f:
                    try:
                        x = json.loads(line)
                        launches[x["mint"]] = x
                    except (ValueError, KeyError):
                        continue
        add_forensics(seed, det, launches.values())
        for name, obj in (("wallet_memory_seed_live.json", seed), ("dump_wallets.json", {"generated": seed["generated"], "dumps": dumps, "wallets": det})):
            p = self.dir / name
            p.with_suffix(".tmp").write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            os.replace(p.with_suffix(".tmp"), p)
        log(f"czarna lista: {seed['dumps']} zrzutow, {seed.get('rigged_launches', 0)} ustawionych startow, {len(seed['bad'])} portfeli, "
            f"{len(seed['bad_creators'])} tworcow")

    def rebuild_smart(self):
        """Co --seed-every-s: lista smart money (tools/smart_wallets.py) -> {dir}/smart_wallets.json."""
        now = self.clock()
        if now - self.idx.get("smart_ts", 0) < self.a.seed_every_s:
            return
        self.idx["smart_ts"] = now
        self.save()
        from tools.smart_wallets import build, parser as sparser
        sa = sparser().parse_args(["--sample", str(self.a.launch_sample)])
        r = build(self.root, self.dir / "smart_wallets.json", sa)
        summ = {"updated_at_ms": int(now * 1000), "rule": r["rule"], "stats": r["stats"], "validation": r["validation"],
                "birdeye": r["birdeye"], "n_smart": len(r["smart"]), "smart": r["smart"][:30],
                "birdeye_smart_traders": r["birdeye_smart_traders"][:30], "external": r["external"]}
        p = self.dir / "ml_smart_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps(summ), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)
        log(f"smart money: {len(r['smart'])} portfeli z {r['stats']['coins']} monet, test: {r['validation']}")

    def step(self):
        self.collect()
        self.process()
        self.prune()
        try:
            self.rebuild_seed()
        except Exception as e:  # noqa: BLE001
            log(f"blad budowy czarnej listy: {type(e).__name__}: {e}")
        try:
            self.rebuild_smart()
        except Exception as e:  # noqa: BLE001
            log(f"blad budowy smart money: {type(e).__name__}: {e}")
        self.save()

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                log(f"blad nagrywania: {type(e).__name__}: {e}")
            time.sleep(self.a.interval)


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="paper_trading")
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--delay-s", type=float, default=3600.0, help="tasma zapisywana tyle s po zdarzeniu")
    ap.add_argument("--late-delay-s", type=float, default=9000.0, help="drugi zapis migracji (dalszy ciag przebiegu) tyle s po migracji; 0 = bez")
    ap.add_argument("--launch-sample", type=float, default=0.10, help="ulamek startow z zapisem tasmy")
    ap.add_argument("--max-pages", type=int, default=150, help="maks. stron po 100 transakcji na monete")
    ap.add_argument("--curve-delay-s", type=float, default=180.0, help="tasma krzywej zmigrowanej monety tyle s po migracji; 0 = bez")
    ap.add_argument("--curve-max-pages", type=int, default=80, help="maks. stron tasmy krzywej (100 transakcji)")
    ap.add_argument("--per-cycle", type=int, default=20, help="maks. monet zapisywanych w jednym cyklu")
    ap.add_argument("--keep-days", type=int, default=30)
    ap.add_argument("--seed-days", type=int, default=7, help="z ilu ostatnich dni startow budowac czarna liste")
    ap.add_argument("--seed-every-s", type=float, default=6 * 3600.0, help="co ile s przebudowa czarnej listy z nagranych danych")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log("start nagrywania danych (migracje, starty) - tylko odczyt")
    Recorder(d, a).run()


if __name__ == "__main__":
    main()
