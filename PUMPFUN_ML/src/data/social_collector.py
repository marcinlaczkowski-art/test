"""Kolektor metadanych i sygnalow spolecznosciowych monet -> Parquet (kazdy wiersz z czasem zebrania recv_ms - bez zagladania w przyszlosc).

  * metadane (dziala bez kluczy): dla kazdej nowej monety z tokens/ (live_collector) pobiera JSON z jej uri (IPFS): opis, X, Telegram,
    strona, obrazek -> social/meta;
  * adaptery (--sources): pumpfun_replies (komentarze pump.fun - endpoint NOT_VERIFIED), x (platne API, X_BEARER_TOKEN),
    reddit (REDDIT_CLIENT_ID/SECRET), telegram (TELEGRAM_API_ID/HASH). Bez klucza adapter jest wylaczony - NIE zapisujemy danych
    zmyslonych. --mock tylko do testow i rozwoju (osobny katalog social_mock/).

  python PUMPFUN_ML/src/data/social_collector.py --out /data/ml --summary-dir /data/paper
"""
import argparse
import hashlib
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[2]))

from src.data.store import PartWriter, write_summary  # noqa: E402

IPFS_GATEWAYS = ("https://ipfs.io/ipfs/", "https://cloudflare-ipfs.com/ipfs/")


def schemas():
    import pyarrow as pa
    i64, s, b = pa.int64(), pa.string(), pa.bool_()
    meta = pa.schema([("mint", s), ("recv_ms", i64), ("created_ms", i64), ("uri", s), ("ok", b), ("description", s), ("twitter", s),
                      ("telegram", s), ("website", s), ("image", s), ("show_name", b), ("raw", s)])
    signals = pa.schema([("mint", s), ("recv_ms", i64), ("source", s), ("mentions", i64), ("authors", i64), ("followers_max", i64),
                         ("text_sample", s)])
    return meta, signals


def fetch_json(url, timeout=8.0):
    req = urllib.request.Request(url, headers={"accept": "application/json", "User-Agent": "research-client"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(200_000).decode("utf-8", errors="replace"))


def meta_urls(uri):
    """uri z CreateEvent -> lista adresow do proby (bramki IPFS dla ipfs:// i /ipfs/)."""
    if not uri:
        return []
    if uri.startswith("ipfs://"):
        cid = uri[7:]
        return [g + cid for g in IPFS_GATEWAYS]
    if "/ipfs/" in uri:
        cid = uri.split("/ipfs/", 1)[1]
        return [uri] + [g + cid for g in IPFS_GATEWAYS if not uri.startswith(g)]
    return [uri] if uri.startswith("http") else []


def meta_row(mint, uri, created_ms, j, recv_ms):
    ok = isinstance(j, dict)
    j = j if ok else {}
    ext = j.get("extensions") if isinstance(j.get("extensions"), dict) else {}

    def pick(k):
        v = j.get(k) or ext.get(k)
        return str(v)[:300] if v else None
    return {"mint": mint, "recv_ms": recv_ms, "created_ms": created_ms, "uri": uri, "ok": ok,
            "description": (str(j.get("description") or "")[:2000] or None) if ok else None, "twitter": pick("twitter"),
            "telegram": pick("telegram"), "website": pick("website"), "image": pick("image"),
            "show_name": bool(j.get("showName")) if ok else None, "raw": json.dumps(j, ensure_ascii=False)[:4000] if ok else None}


class Adapter:
    """Zrodlo sygnalow spolecznosciowych dla monety -> dict (mentions, authors, followers_max, text_sample) albo None."""
    name, env = "base", ()

    def enabled(self):
        return all(os.environ.get(k) for k in self.env)

    def query(self, mint, symbol):  # pragma: no cover - wymaga kluczy
        raise NotImplementedError


class XAdapter(Adapter):
    name, env = "x", ("X_BEARER_TOKEN",)  # X API v2 recent search - platne; NOT_VERIFIED


class RedditAdapter(Adapter):
    name, env = "reddit", ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET")  # NOT_VERIFIED


class TelegramAdapter(Adapter):
    name, env = "telegram", ("TELEGRAM_API_ID", "TELEGRAM_API_HASH")  # NOT_VERIFIED


class PumpRepliesAdapter(Adapter):
    name, env = "pumpfun_replies", ("PUMPFUN_REPLIES_URL",)  # endpoint komentarzy pump.fun NOT_VERIFIED - podaj adres, gdy sprawdzony


class MockAdapter(Adapter):
    """Deterministyczne dane testowe (hash minta) - tylko --mock, zapis do social_mock/."""
    name = "mock"

    def enabled(self):
        return True

    def query(self, mint, symbol):
        h = int(hashlib.sha256(mint.encode()).hexdigest()[:8], 16)
        return {"mentions": h % 50, "authors": h % 20, "followers_max": h % 100_000, "text_sample": f"${symbol or '?'} mock"}


ADAPTERS = {"x": XAdapter, "reddit": RedditAdapter, "telegram": TelegramAdapter, "pumpfun_replies": PumpRepliesAdapter}


class Social:
    def __init__(self, out, summary_dir, a, fetch=fetch_json, clock=time.time, sleep=time.sleep):
        self.out, self.summary_dir, self.a, self.fetch, self.clock, self.sleep = Path(out), summary_dir, a, fetch, clock, sleep
        m, s = schemas()
        sig_table = "social_mock" if a.mock else "social_signals"
        self.w = {"meta": PartWriter(self.out, "social_meta", m, clock), "signals": PartWriter(self.out, sig_table, s, clock)}
        self.adapters = [MockAdapter()] if a.mock else [ADAPTERS[n]() for n in a.sources if n in ADAPTERS]
        self.adapters = [x for x in self.adapters if x.enabled()]
        self.done_files = set()
        self.queue = []  # (created_ms, mint, uri, symbol) - najnowsze najpierw
        self.st = {"started": int(clock()), "meta_ok": 0, "meta_fail": 0, "skipped_old": 0, "signals": 0,
                   "adapters": [x.name for x in self.adapters]}
        self.last_flush = clock()

    def scan_tokens(self):
        """Nowe pliki tokens/ z live_collector -> kolejka."""
        import pyarrow.parquet as pq
        root = self.out / "tokens"
        files = sorted(root.rglob("*.parquet"))[-50:] if root.exists() else []
        for f in files:
            if str(f) in self.done_files:
                continue
            self.done_files.add(str(f))
            try:
                t = pq.read_table(f, columns=["mint", "uri", "recv_ms", "symbol"]).to_pylist()
            except Exception:  # noqa: BLE001
                continue
            self.queue += [(r["recv_ms"], r["mint"], r["uri"], r["symbol"]) for r in t if r.get("mint")]
        self.queue.sort(reverse=True)

    def work(self, budget_s):
        t_end = self.clock() + budget_s
        now_ms = int(self.clock() * 1000)
        old = [q for q in self.queue if now_ms - q[0] > self.a.max_age_s * 1000]
        self.st["skipped_old"] += len(old)
        self.queue = [q for q in self.queue if now_ms - q[0] <= self.a.max_age_s * 1000]
        while self.queue and self.clock() < t_end:
            created, mint, uri, symbol = self.queue.pop(0)
            j = None
            for u in meta_urls(uri):
                try:
                    j = self.fetch(u)
                    break
                except Exception:  # noqa: BLE001
                    continue
            self.st["meta_ok" if isinstance(j, dict) else "meta_fail"] += 1
            self.w["meta"].add(meta_row(mint, uri, created, j, int(self.clock() * 1000)))
            for ad in self.adapters:
                try:
                    r = ad.query(mint, symbol)
                except Exception:  # noqa: BLE001
                    r = None
                if r:
                    self.st["signals"] += 1
                    self.w["signals"].add({"mint": mint, "recv_ms": int(self.clock() * 1000), "source": ad.name, **r})
            self.sleep(1.0 / self.a.rps)

    def step(self):
        self.scan_tokens()
        self.work(self.a.interval)
        if self.clock() - self.last_flush >= self.a.flush_s:
            self.last_flush = self.clock()
            for w in self.w.values():
                w.flush()
            if self.summary_dir:
                write_summary(self.summary_dir, "social", {**self.st, "queue": len(self.queue)})

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                print(f"social_collector: {type(e).__name__}: {e}", flush=True)
                self.sleep(10)


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="ml_data")
    ap.add_argument("--summary-dir", default=None)
    ap.add_argument("--sources", nargs="*", default=["pumpfun_replies", "x", "reddit", "telegram"])
    ap.add_argument("--mock", action="store_true", help="dane testowe zamiast prawdziwych adapterow (zapis do social_mock/)")
    ap.add_argument("--rps", type=float, default=2.0, help="pobran metadanych na sekunde")
    ap.add_argument("--max-age-s", type=float, default=1800.0, help="pomijaj monety starsze (zaleglosci) - liczy sie czas zebrania")
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--flush-s", type=float, default=600.0)
    return ap


def main():
    a = parser().parse_args()
    print(f"social_collector: start, zapis do {a.out}", flush=True)
    Social(a.out, a.summary_dir, a).run()


if __name__ == "__main__":
    main()
