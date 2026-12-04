"""Statystyki zapytan sieciowych procesu (do diagnozy wolnych cykli): per serwer liczba, laczny i najdluzszy czas, bledy."""
import threading
import time
from urllib.parse import urlparse

_L = threading.Lock()
STATS = {}
SINCE = time.time()


def record(url, dt, ok=True):
    host = urlparse(url).netloc or url[:40]
    with _L:
        s = STATS.setdefault(host, {"n": 0, "total_s": 0.0, "max_s": 0.0, "errors": 0, "slow": 0})
        s["n"] += 1
        s["total_s"] += dt
        s["max_s"] = max(s["max_s"], dt)
        s["errors"] += 0 if ok else 1
        s["slow"] += dt > 5


def snapshot():
    with _L:
        return {"since": int(SINCE), "hosts": {h: {**v, "total_s": round(v["total_s"], 1), "max_s": round(v["max_s"], 2)}
                                               for h, v in sorted(STATS.items(), key=lambda kv: -kv[1]["total_s"])}}
