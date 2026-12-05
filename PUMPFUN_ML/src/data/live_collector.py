"""Kolektor transakcji pump.fun na zywo -> Parquet (tylko odczyt, bez kluczy portfela, bez transakcji).

Cel: dane do nauki modelu wylapujacego wczesne wybicia (start -> 20-200x) - KAZDA transakcja kazdej monety na krzywej od pierwszej
sekundy, z dokladnym slotem i kolejnoscia (Δt), rezerwami krzywej (cena, kapitalizacja, postep) i portfelem. Bez probkowania -
model musi widziec tez monety, ktore nie wybily (inaczej uczy sie na samych zwyciezcach).

Zrodla (--source):
  helius      (domyslne) WebSocket logsSubscribe {"mentions": [program pump.fun]} na wezle z SOLANA_RPC / SOLANA_WS - wszystkie transakcje
              programu w jednym strumieniu; zdarzenia z "Program data" (TradeEvent, CreateEvent). Slot z kontekstu powiadomienia.
  pumpportal  darmowe subscribeNewToken + subscribeMigration (starty i migracje); transakcje tokenow (subscribeTokenTrade) sa platne
              (0,01 SOL / 10 tys. zdarzen, klucz PUMPPORTAL_API_KEY) - tylko z --pp-trades.
  yellowstone interfejs pod Yellowstone gRPC (Geyser) - wymaga platnego dostepu; NOT_VERIFIED, nie zaimplementowane.

Wyjscie ({--out}):
  trades/RRRR-MM-DD/*.parquet  slot, sig, ev, recv_ms, ts, mint, is_buy, sol, tok, user, vsr, vtr, rsr, rtr, creator
  tokens/RRRR-MM-DD/*.parquet  slot, sig, recv_ms, ts, mint, name, symbol, uri, curve, user, creator, src
  migrations/RRRR-MM-DD/*.parquet  recv_ms, mint, sig, pool, src
  {--summary-dir}/ml_live_summary.json - stan dla strony ml.html

  python PUMPFUN_ML/src/data/live_collector.py --out /data/ml --summary-dir /data/paper
  python PUMPFUN_ML/src/data/live_collector.py --probe-s 60     # pomiar strumienia (wiadomosci, MB/min) bez zapisu
"""
import argparse
import collections
import json
import os
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[2]))  # PUMPFUN_ML
sys.path.insert(0, str(HERE.parents[3] / "PUMPFUN_ALPHA_RESEARCH_V2_2"))  # klient WebSocket z tools/price_stream.py

from src.data.events import PUMP_PROGRAM, events_from_logs  # noqa: E402
from src.data.store import PartWriter, disk_usage, prune_days, write_summary  # noqa: E402

PUMPPORTAL = "wss://pumpportal.fun/api/data"


def schemas():
    import pyarrow as pa
    i64, s, b = pa.int64(), pa.string(), pa.bool_()
    trades = pa.schema([("slot", i64), ("sig", s), ("ev", pa.int16()), ("recv_ms", i64), ("ts", i64), ("mint", s), ("is_buy", b),
                        ("sol", i64), ("tok", i64), ("user", s), ("vsr", i64), ("vtr", i64), ("rsr", i64), ("rtr", i64), ("creator", s)])
    tokens = pa.schema([("slot", i64), ("sig", s), ("recv_ms", i64), ("ts", i64), ("mint", s), ("name", s), ("symbol", s), ("uri", s),
                        ("curve", s), ("user", s), ("creator", s), ("src", s)])
    migrations = pa.schema([("recv_ms", i64), ("mint", s), ("sig", s), ("pool", s), ("src", s)])
    return trades, tokens, migrations


def ws_url_from_env():
    ws = os.environ.get("SOLANA_WS") or ""
    if ws:
        return ws
    rpc = os.environ.get("SOLANA_RPC") or ""
    return rpc.replace("https://", "wss://").replace("http://", "ws://") if rpc else ""


class Collector:
    def __init__(self, out, summary_dir, flush_s=300.0, keep_days=30, write=True, clock=time.time):
        self.out, self.summary_dir, self.flush_s, self.keep_days, self.write, self.clock = (
            Path(out), Path(summary_dir) if summary_dir else None, flush_s, keep_days, write, clock)
        self.lock = threading.Lock()
        self.w = None
        if write:
            t, k, m = schemas()
            self.w = {"trades": PartWriter(self.out, "trades", t, clock), "tokens": PartWriter(self.out, "tokens", k, clock),
                      "migrations": PartWriter(self.out, "migrations", m, clock)}
        self.st = {"started": int(clock()), "msgs": 0, "bytes": 0, "tx": 0, "tx_err": 0, "trades": 0, "creates": 0, "amm": 0,
                   "migrations": 0, "reconnects": 0, "errors": 0, "last_msg": None, "last_flush": None, "sources": {}}
        self.minutes = collections.deque(maxlen=60)  # (minuta, wiadomosci, MB, transakcje, starty)
        self.cur_min = None
        self.mints_hour = {}  # mint -> ostatnia transakcja (aktywne monety w ostatniej godzinie)
        self.last_flush = clock()

    # ------------------------------------------------------------ wejscie ze zrodel
    def on_message(self, nbytes):
        now = self.clock()
        m = int(now // 60)
        with self.lock:
            self.st["msgs"] += 1
            self.st["bytes"] += nbytes
            self.st["last_msg"] = int(now)
            if self.cur_min is None or self.cur_min[0] != m:
                if self.cur_min:
                    self.minutes.append(tuple(self.cur_min))
                self.cur_min = [m, 0, 0.0, 0, 0]
            self.cur_min[1] += 1
            self.cur_min[2] += nbytes / 1e6

    def on_tx(self, slot, sig, err, logs, recv_ms):
        """Jedna transakcja programu pump.fun (z logow)."""
        with self.lock:
            self.st["tx"] += 1
            if err:
                self.st["tx_err"] += 1
                return
            for i, e in enumerate(events_from_logs(logs)):
                if e["kind"] == "trade":
                    self.st["trades"] += 1
                    if self.cur_min:
                        self.cur_min[3] += 1
                    self.mints_hour[e["mint"]] = recv_ms
                    if self.w:
                        self.w["trades"].add({"slot": slot, "sig": sig, "ev": i, "recv_ms": recv_ms, "ts": e["ts"], "mint": e["mint"],
                                              "is_buy": e["is_buy"], "sol": e["sol"], "tok": e["tok"], "user": e["user"], "vsr": e["vsr"],
                                              "vtr": e["vtr"], "rsr": e["rsr"], "rtr": e["rtr"], "creator": e["creator"]})
                elif e["kind"] == "create":
                    self.st["creates"] += 1
                    if self.cur_min:
                        self.cur_min[4] += 1
                    if self.w:
                        self.w["tokens"].add({"slot": slot, "sig": sig, "recv_ms": recv_ms, **{k: e.get(k) for k in (
                            "ts", "mint", "name", "symbol", "uri", "curve", "user", "creator")}, "src": "helius"})
                elif e["kind"] == "amm":
                    self.st["amm"] += 1

    def on_pumpportal(self, j, recv_ms):
        """Wiadomosc PumpPortal: start (txType create) albo migracja."""
        with self.lock:
            mint = j.get("mint")
            if not mint:
                return
            if j.get("txType") == "create":
                if self.w:
                    self.w["tokens"].add({"slot": None, "sig": j.get("signature"), "recv_ms": recv_ms, "ts": None, "mint": mint,
                                          "name": j.get("name"), "symbol": j.get("symbol"), "uri": j.get("uri"),
                                          "curve": j.get("bondingCurveKey"), "user": j.get("traderPublicKey"), "creator": None,
                                          "src": "pumpportal"})
            elif j.get("txType") == "migrate" or j.get("pool"):
                self.st["migrations"] += 1
                if self.w:
                    self.w["migrations"].add({"recv_ms": recv_ms, "mint": mint, "sig": j.get("signature"), "pool": j.get("pool"),
                                              "src": "pumpportal"})

    # ------------------------------------------------------------ zapis i stan
    def flush(self, force=False):
        now = self.clock()
        if not force and now - self.last_flush < self.flush_s:
            return
        self.last_flush = now
        with self.lock:
            writers = list(self.w.values()) if self.w else []
            cutoff = (now - 3600) * 1000
            self.mints_hour = {k: v for k, v in self.mints_hour.items() if v >= cutoff}
        for w in writers:
            try:
                w.flush()
            except Exception as e:  # noqa: BLE001
                self.st["errors"] += 1
                print(f"live_collector: zapis {w.table}: {type(e).__name__}: {e}", flush=True)
        self.st["last_flush"] = int(now)
        if self.w:
            prune_days(self.out, self.keep_days, now)
        self.summary()

    def rates(self):
        with self.lock:
            mins = list(self.minutes)[-10:]
        if not mins:
            return {}
        n = len(mins)
        return {"msgs_per_min": round(sum(x[1] for x in mins) / n), "mb_per_min": round(sum(x[2] for x in mins) / n, 2),
                "trades_per_min": round(sum(x[3] for x in mins) / n), "creates_per_min": round(sum(x[4] for x in mins) / n, 1)}

    def summary(self):
        if not self.summary_dir:
            return
        with self.lock:
            st = dict(self.st)
            active = len(self.mints_hour)
        data = {**st, **self.rates(), "active_mints_1h": active,
                "rows": {k: w.n_rows for k, w in (self.w or {}).items()},
                "disk": disk_usage(self.out) if self.w else {}}
        write_summary(self.summary_dir, "live", data)


# ---------------------------------------------------------------- zrodla
def helius_loop(col, url, stop, commitment="confirmed"):
    from tools.price_stream import WS
    while not stop.is_set():
        try:
            ws = WS(url)
            ws.send({"jsonrpc": "2.0", "id": 1, "method": "logsSubscribe",
                     "params": [{"mentions": [PUMP_PROGRAM]}, {"commitment": commitment}]})
            col.st["sources"]["helius"] = "polaczono"
            while not stop.is_set():
                m = ws.recv(1.0)
                if not m:
                    continue
                recv_ms = int(time.time() * 1000)
                col.on_message(len(m))
                j = json.loads(m)
                if j.get("method") != "logsNotification":
                    if "error" in j:
                        col.st["sources"]["helius"] = f"blad: {str(j['error'])[:120]}"
                    continue
                r = j["params"]["result"]
                v = r.get("value") or {}
                col.on_tx(r.get("context", {}).get("slot"), v.get("signature"), v.get("err"), v.get("logs"), recv_ms)
        except Exception as e:  # noqa: BLE001
            col.st["reconnects"] += 1
            col.st["sources"]["helius"] = f"rozlaczono: {type(e).__name__}"
            print(f"live_collector: helius: {type(e).__name__}: {str(e)[:120]}", flush=True)
            stop.wait(3)


def pumpportal_loop(col, stop, trades_key=None):
    from tools.price_stream import WS
    url = PUMPPORTAL + (f"?api-key={trades_key}" if trades_key else "")
    while not stop.is_set():
        try:
            ws = WS(url)
            ws.send({"method": "subscribeNewToken"})
            ws.send({"method": "subscribeMigration"})
            col.st["sources"]["pumpportal"] = "polaczono"
            while not stop.is_set():
                m = ws.recv(1.0)
                if not m:
                    continue
                try:
                    j = json.loads(m)
                except ValueError:
                    continue
                if isinstance(j, dict):
                    col.on_pumpportal(j, int(time.time() * 1000))
        except Exception as e:  # noqa: BLE001
            col.st["sources"]["pumpportal"] = f"rozlaczono: {type(e).__name__}"
            print(f"live_collector: pumpportal: {type(e).__name__}: {str(e)[:120]}", flush=True)
            stop.wait(10)


def yellowstone_loop(col, stop, endpoint=None, token=None):
    """Yellowstone gRPC (Geyser): SubscribeRequest z filtrem transakcji programu pump.fun -> col.on_tx(...).
    NOT_VERIFIED: wymaga platnego dostepu (np. Helius LaserStream / Triton) i pakietu grpcio + wygenerowanych protobufow."""
    raise NotImplementedError("Yellowstone gRPC: brak dostepu - uzyj --source helius")


# ---------------------------------------------------------------- uruchomienie
def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="ml_data")
    ap.add_argument("--summary-dir", default=None)
    ap.add_argument("--source", default="helius", choices=["helius", "pumpportal", "yellowstone"])
    ap.add_argument("--pumpportal", action="store_true", help="dodatkowo darmowe starty i migracje z PumpPortal")
    ap.add_argument("--pp-trades", action="store_true", help="transakcje z PumpPortal (platne, PUMPPORTAL_API_KEY)")
    ap.add_argument("--commitment", default="confirmed")
    ap.add_argument("--flush-s", type=float, default=300.0)
    ap.add_argument("--keep-days", type=int, default=30)
    ap.add_argument("--probe-s", type=float, default=0.0, help="tylko pomiar strumienia przez tyle s (bez zapisu), wynik na ekran")
    return ap


def main():
    a = parser().parse_args()
    probe = a.probe_s > 0
    col = Collector(a.out, None if probe else a.summary_dir, a.flush_s, a.keep_days, write=not probe)
    stop = threading.Event()
    threads = []
    if a.source == "helius":
        url = ws_url_from_env()
        if not url:
            sys.exit("brak SOLANA_WS / SOLANA_RPC (adres wezla z kluczem w .env)")
        threads.append(threading.Thread(target=helius_loop, args=(col, url, stop, a.commitment), daemon=True))
    elif a.source == "yellowstone":
        yellowstone_loop(col, stop)
    if a.source == "pumpportal" or a.pumpportal:
        key = os.environ.get("PUMPPORTAL_API_KEY") if a.pp_trades else None
        threads.append(threading.Thread(target=pumpportal_loop, args=(col, stop, key), daemon=True))
    for t in threads:
        t.start()
    print(f"live_collector: start ({a.source}{' + pumpportal' if a.pumpportal else ''}), {'POMIAR ' + str(a.probe_s) + ' s' if probe else 'zapis do ' + a.out}",
          flush=True)
    t0 = time.time()
    try:
        while True:
            time.sleep(1)
            if probe:
                if time.time() - t0 >= a.probe_s:
                    break
                continue
            col.flush()
    finally:
        stop.set()
    if probe:
        el = time.time() - t0
        st = col.st
        print(json.dumps({"seconds": round(el), "msgs_per_min": round(st["msgs"] / el * 60), "mb_per_min": round(st["bytes"] / el * 60 / 1e6, 2),
                          "tx_per_min": round(st["tx"] / el * 60), "tx_err_pct": round(100 * st["tx_err"] / max(1, st["tx"]), 1),
                          "trades_per_min": round(st["trades"] / el * 60), "creates_per_min": round(st["creates"] / el * 60, 1),
                          "active_mints": len(col.mints_hour), "est_gb_per_day_raw": round(st["bytes"] / el * 86400 / 1e9, 1),
                          "sources": st["sources"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
