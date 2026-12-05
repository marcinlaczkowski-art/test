"""Kolektor list pump.fun i swiec 1 min -> Parquet: ETYKIETY do nauki (ktora moneta zostala "popularna", ile urosla) i dane
monet dojrzalych (falowanie jak NIO: moneta kilkutygodniowa, wahania 30-50% w ciagu godzin).

  * co --board-every s: zrzut list Popularne (trending), Najwieksze ruchy (movers), Zmigrowane (graduated) - pozycja, kapitalizacja,
    posiadacze, obrot, plynnosc, wiek -> boards/; pierwsze pojawienie sie monety na liscie Popularne -> popular/ (czas, MC, wiek);
  * swiece 1 min (pump.fun /candles) dla monet z list: przy pierwszym pojawieniu (od startu monety, maks. --candle-back-h h wstecz)
    i potem co --candle-every-h h -> candles/ (dla dojrzalych monet: ciagla historia ceny do modelu fal).
Zapytania przez wspolnego posrednika (PF_BASE, tools/pf_proxy.py), tempo --rps.

  python PUMPFUN_ML/src/data/market_collector.py --out /data/ml --summary-dir /data/paper
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[2]))

from src.data.store import PartWriter, disk_usage, write_summary  # noqa: E402

PF = os.environ.get("PF_BASE") or "https://frontend-api-v3.pump.fun"
SOL_CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
BOARDS = (("popular", "trending"), ("movers", "movers"), ("graduated", "graduated"))
NUM_FIELDS = ("usd_market_cap", "ath_market_cap", "holder_count", "top10_share_bps", "volume_1h_usd", "volume_24h_usd",
              "canonical_pool_liquidity_usd", "price_change_1h", "price_change_24h", "reply_count", "created_timestamp",
              "graduated_timestamp")
STR_FIELDS = ("symbol", "name", "creator", "twitter", "telegram", "website", "launchpad", "image_uri")


def schemas():
    import pyarrow as pa
    i64, f64, s = pa.int64(), pa.float64(), pa.string()
    boards = pa.schema([("ts", i64), ("board", s), ("rank", pa.int32()), ("mint", s), ("chain", s)]
                       + [(k, f64) for k in NUM_FIELDS] + [(k, s) for k in STR_FIELDS] + [("extra", s)])
    popular = pa.schema([("ts", i64), ("mint", s), ("symbol", s), ("rank", pa.int32()), ("usd_market_cap", f64),
                         ("created_timestamp", f64), ("age_h", f64)])
    candles = pa.schema([("mint", s), ("t", i64), ("o", f64), ("h", f64), ("l", f64), ("c", f64), ("vol_usd", f64), ("fetched", i64)])
    return boards, popular, candles


def http_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"accept": "application/json", "User-Agent": "research-client"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return None


def num(v):
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def board_row(ts, board, rank, c):
    scal = {k: v for k, v in c.items() if isinstance(v, (int, float, str, bool)) and k not in NUM_FIELDS + STR_FIELDS}
    return {"ts": ts, "board": board, "rank": rank, "mint": c.get("mint"), "chain": c.get("chain_id"),
            **{k: num(c.get(k)) for k in NUM_FIELDS}, **{k: (str(c[k])[:300] if c.get(k) is not None else None) for k in STR_FIELDS},
            "extra": json.dumps(scal, ensure_ascii=False)[:4000]}


def candle_rows(mint, candles, fetched):
    out = []
    for c in candles or []:
        try:
            out.append({"mint": mint, "t": int(c["openTimeMs"]) // 1000, "o": float(c["open"]), "h": float(c["high"]),
                        "l": float(c["low"]), "c": float(c["close"]), "vol_usd": float(c.get("volumeUsd") or 0), "fetched": fetched})
        except (KeyError, TypeError, ValueError):
            continue
    return out


class Market:
    def __init__(self, out, summary_dir, a, get=None, clock=time.time, sleep=time.sleep):
        self.out, self.summary_dir, self.a, self.clock, self.sleep = Path(out), summary_dir, a, clock, sleep
        self.get = get or http_json
        b, p, c = schemas()
        self.w = {"boards": PartWriter(out, "boards", b, clock), "popular": PartWriter(out, "popular", p, clock),
                  "candles": PartWriter(out, "candles", c, clock)}
        self.state_path = self.out / "market_state.json"
        try:
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("popular_seen", {})  # mint -> pierwszy raz na liscie Popularne
        self.state.setdefault("coins", {})  # mint -> {"created": s, "last_candles": s, "first_seen": s}
        self.st = {"started": int(clock()), "board_snaps": 0, "popular_new": 0, "candle_req": 0, "candle_rows": 0, "errors": 0}
        self.last_board = 0.0
        self.last_req = 0.0
        self.last_flush = clock()

    def fetch(self, url):
        w = 1.0 / self.a.rps - (self.clock() - self.last_req)
        if w > 0:
            self.sleep(w)
        self.last_req = self.clock()
        return self.get(url)

    def boards(self):
        now = self.clock()
        if now - self.last_board < self.a.board_every:
            return
        self.last_board = now
        ts = int(now)
        for name, path in BOARDS:
            j = self.fetch(f"{PF}/coins/boards/{path}?limit=100")
            coins = (j or {}).get("coins") if isinstance(j, dict) else None
            if not coins:
                self.st["errors"] += 1
                continue
            self.st["board_snaps"] += 1
            for rank, c in enumerate(coins, 1):
                if not str(c.get("chain_id", "")).startswith("solana") or not c.get("mint"):
                    continue
                m = c["mint"]
                self.w["boards"].add(board_row(ts, name, rank, c))
                created = (num(c.get("created_timestamp")) or 0) / 1000 or None
                info = self.state["coins"].setdefault(m, {"first_seen": ts, "created": created, "last_candles": 0})
                info["seen"] = ts
                if name == "popular" and m not in self.state["popular_seen"]:
                    self.state["popular_seen"][m] = ts
                    self.st["popular_new"] += 1
                    self.w["popular"].add({"ts": ts, "mint": m, "symbol": c.get("symbol"), "rank": rank,
                                           "usd_market_cap": num(c.get("usd_market_cap")), "created_timestamp": num(c.get("created_timestamp")),
                                           "age_h": round((now - created) / 3600, 2) if created else None})

    def candles(self):
        """Swiece dla monet z list: najpierw nigdy nie pobrane, potem najstarsze pobrania; maks. --candles-per-cycle monet."""
        now = self.clock()
        due = [(info.get("last_candles", 0), m) for m, info in self.state["coins"].items()
               if now - info.get("seen", 0) < 86400 and now - info.get("last_candles", 0) >= self.a.candle_every_h * 3600]
        for _, m in sorted(due)[: self.a.candles_per_cycle]:
            info = self.state["coins"][m]
            start = max(info.get("last_candles") or 0, info.get("created") or 0, now - self.a.candle_back_h * 3600)
            to_ms, rows = int(now * 1000), []
            for _ in range(self.a.max_pages):
                j = self.fetch(f"{PF}/candles/{SOL_CHAIN}/{m}?res=1m&to={to_ms}&limit={self.a.page}")
                self.st["candle_req"] += 1
                cs = (j or {}).get("candles") if isinstance(j, dict) else j
                if not isinstance(cs, list) or not cs:
                    break
                cs = [c for c in cs if int(c.get("openTimeMs") or 0) <= to_ms]  # tylko nowe (API moze ignorowac "to")
                if not cs:
                    break
                rows += candle_rows(m, cs, int(now))
                oldest = min(int(c.get("openTimeMs") or 0) for c in cs)
                if oldest / 1000 <= start or oldest >= to_ms:  # API moze zwracac mniej niz limit - stronicujemy do startu
                    break
                to_ms = oldest - 1
            for r in rows:
                if r["t"] >= start - 60:
                    self.w["candles"].add(r)
                    self.st["candle_rows"] += 1
            info["last_candles"] = int(now)

    def prune_state(self):
        now = self.clock()
        self.state["coins"] = {m: i for m, i in self.state["coins"].items() if now - i.get("seen", 0) < 3 * 86400}
        self.state["popular_seen"] = {m: t for m, t in self.state["popular_seen"].items() if now - t < 30 * 86400}

    def save(self):
        tmp = self.state_path.with_suffix(".tmp")
        self.out.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(self.state), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def step(self):
        self.boards()
        self.candles()
        if self.clock() - self.last_flush >= self.a.flush_s:
            self.last_flush = self.clock()
            for w in self.w.values():
                w.flush()
        self.prune_state()
        self.save()
        if self.summary_dir:
            last = sorted(self.state["popular_seen"].items(), key=lambda kv: -kv[1])[:20]
            write_summary(self.summary_dir, "market", {**self.st, "coins_tracked": len(self.state["coins"]),
                                                       "popular_30d": len(self.state["popular_seen"]),
                                                       "popular_last": [{"mint": m, "ts": t} for m, t in last],
                                                       "disk": disk_usage(self.out)})

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                self.st["errors"] += 1
                print(f"market_collector: {type(e).__name__}: {e}", flush=True)
            self.sleep(self.a.interval)


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="ml_data")
    ap.add_argument("--summary-dir", default=None)
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--flush-s", type=float, default=900.0, help="co ile s zapis plikow Parquet")
    ap.add_argument("--board-every", type=float, default=120.0)
    ap.add_argument("--rps", type=float, default=0.5, help="maks. zapytan/s (wspolny limit posrednika: 3/s na wszystkie uslugi)")
    ap.add_argument("--candle-every-h", type=float, default=6.0)
    ap.add_argument("--candle-back-h", type=float, default=48.0)
    ap.add_argument("--candles-per-cycle", type=int, default=4)
    ap.add_argument("--page", type=int, default=1000)
    ap.add_argument("--max-pages", type=int, default=4)
    return ap


def main():
    a = parser().parse_args()
    print(f"market_collector: start, zapis do {a.out}", flush=True)
    Market(a.out, a.summary_dir, a).run()


if __name__ == "__main__":
    main()
