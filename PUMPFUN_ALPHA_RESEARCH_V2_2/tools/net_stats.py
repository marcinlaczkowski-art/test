"""Statystyki zapytan sieciowych procesu (do diagnozy wolnych cykli): per serwer liczba, laczny i najdluzszy czas, bledy."""
import threading
import time
from urllib.parse import urlparse

_L = threading.Lock()
STATS = {}
SINCE = time.time()


def record(url, dt, ok=True, code=None):
    host = urlparse(url).netloc or url[:40]
    with _L:
        s = STATS.setdefault(host, {"n": 0, "total_s": 0.0, "max_s": 0.0, "errors": 0, "slow": 0})
        if code:
            s.setdefault("codes", {})[str(code)] = s.get("codes", {}).get(str(code), 0) + 1
        s["n"] += 1
        s["total_s"] += dt
        s["max_s"] = max(s["max_s"], dt)
        s["errors"] += 0 if ok else 1
        s["slow"] += dt > 5


def wait(seconds):
    """Czas czekania po odmowie (429) - liczony osobno, bo to on (a nie same zapytania) spowalnia cykle."""
    with _L:
        w = STATS.setdefault("_czekanie_po_429", {"n": 0, "total_s": 0.0, "max_s": 0.0, "errors": 0, "slow": 0})
        w["n"] += 1
        w["total_s"] += seconds
        w["max_s"] = max(w["max_s"], seconds)
    time.sleep(seconds)


def snapshot():
    with _L:
        return {"since": int(SINCE), "hosts": {h: {**v, "total_s": round(v["total_s"], 1), "max_s": round(v["max_s"], 2)}
                                               for h, v in sorted(STATS.items(), key=lambda kv: -kv[1]["total_s"])}}
