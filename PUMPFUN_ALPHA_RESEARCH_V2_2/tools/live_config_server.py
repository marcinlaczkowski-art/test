"""
Zapis ustawien bota livepart ze strony (strategia, stawka, limity, start/stop) - mala usluga HTTP za nginx (/api/livepart/config).

GET  -> biezace ustawienia, lista strategii i zakresy limitow (bez hasla).
POST -> JSON {"password": ..., + zmieniane pola: profiles, stake, running, max_entry_gap, max_impact, daily_loss_usd,
        max_buys_day, max_open}; pola nieprzeslane zostaja bez zmian.
Haslo: zmienna LIVE_CONFIG_PASSWORD (min. 10 znakow; bez niej zapis jest wylaczony). Po 5 blednych haslach w 10 min zapis
jest blokowany na 10 min (dla wszystkich - utrudnia zgadywanie).

  LIVE_CONFIG_PASSWORD=... python tools/live_config_server.py --dir /data/paper --port 8080
"""
import argparse
import hmac
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import live_profiles as LP  # noqa: E402

MAX_BODY = 4096
RESETTABLE = ("realpaper", "realpaper2", "realpaper3", "realhub", "realpump", "reallate", "real2min", "v3sim", "v3sim2", "v3sim50", "curvesim", "curve98", "curve99", "curve94", "maturebot", "maturewave", "maturedip", "maturedip2", "matureosc")
DECIDABLE = ("maturebot", "maturewave", "maturedip", "maturedip2")  # pozycje po tygodniu: trzymaj (+7 dni) / zamknij
FAIL_LIMIT, FAIL_WINDOW_S = 5, 600


class ConfigApp:
    def __init__(self, d, password, max_stake, clock=time.time):
        self.dir, self.password, self.max_stake, self.clock = d, password or "", max_stake, clock
        self.fails, self.lock = [], threading.Lock()

    @property
    def enabled(self):
        return len(self.password) >= 10

    def info(self):
        return {"config": LP.load(self.dir, self.max_stake), "enabled": self.enabled, "max_stake": self.max_stake,
                "min_stake": LP.MIN_STAKE, "limits": {k: list(v) for k, v in LP.LIMITS.items()},
                "profiles": [{"id": k, "label": v["label"]} for k, v in LP.PROFILES.items()]}

    def check(self, body, now):
        """None (haslo dobre) albo (kod HTTP, odpowiedz). Wolac pod self.lock."""
        self.fails = [t for t in self.fails if now - t < FAIL_WINDOW_S]
        if not self.enabled:
            return 403, {"error": "zapis wyłączony - ustaw LIVE_CONFIG_PASSWORD na serwerze"}
        if len(self.fails) >= FAIL_LIMIT:
            return 429, {"error": "za dużo błędnych haseł - spróbuj za 10 min"}
        if not isinstance(body, dict) or not hmac.compare_digest(str(body.get("password", "")).encode(), self.password.encode()):
            self.fails.append(now)
            return 401, {"error": "złe hasło"}
        return None

    def reset(self, body, name="realpaper"):
        """Symulacja realna od nowa: bot przenosi wyniki do archiwum i zaczyna z czysta lista (plik {name}_RESET)."""
        if name not in RESETTABLE:
            return 404, {"error": "brak"}
        with self.lock:
            err = self.check(body, self.clock())
            if err:
                return err
            (self.dir / f"{name}_RESET").write_text(str(int(self.clock())), encoding="utf-8")
            return 200, {"ok": True}

    def decide(self, body, name):
        """Decyzja dla pozycji po tygodniu (boty DOJRZAŁE): dopisanie do {name}_DECISIONS.jsonl, bot wykonuje w kolejnym cyklu."""
        if name not in DECIDABLE:
            return 404, {"error": "brak"}
        with self.lock:
            err = self.check(body, self.clock())
            if err:
                return err
            row = {"strategy": body.get("strategy"), "mint": body.get("mint"), "entry_ts": body.get("entry_ts"), "action": body.get("action")}
            bad = (row["action"] not in ("hold", "close") or not isinstance(row["strategy"], str) or len(row["strategy"]) > 20
                   or not isinstance(row["mint"], str) or not 20 <= len(row["mint"]) <= 64 or not isinstance(row["entry_ts"], int))
            if bad:
                return 400, {"error": "złe dane decyzji"}
            with open(self.dir / f"{name}_DECISIONS.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({**row, "ts": int(self.clock())}) + chr(10))
            return 200, {"ok": True}

    def update(self, body):
        """(kod HTTP, odpowiedz)."""
        with self.lock:
            now = self.clock()
            self.fails = [t for t in self.fails if now - t < FAIL_WINDOW_S]
            if not self.enabled:
                return 403, {"error": "zapis wyłączony - ustaw LIVE_CONFIG_PASSWORD na serwerze"}
            if len(self.fails) >= FAIL_LIMIT:
                return 429, {"error": "za dużo błędnych haseł - spróbuj za 10 min"}
            if not isinstance(body, dict) or not hmac.compare_digest(str(body.get("password", "")).encode(), self.password.encode()):
                self.fails.append(now)
                return 401, {"error": "złe hasło"}
            cur = LP.load(self.dir, self.max_stake)
            new = {**cur, **{k: v for k, v in body.items() if k in ("profiles", "stake", "running", "pump_only", *LP.LIMITS)}}
            try:
                saved = LP.save(self.dir, new, self.max_stake)
            except ValueError as e:
                return 400, {"error": str(e)}
            return 200, {"ok": True, "config": saved}


def handler(app):
    class H(BaseHTTPRequestHandler):
        server_version = "liveconfig"

        def send(self, code, obj):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            if self.path.split("?")[0] != "/api/livepart/config":
                return self.send(404, {"error": "brak"})
            self.send(200, app.info())

        def do_POST(self):  # noqa: N802
            path = self.path.split("?")[0]
            allowed = ["/api/livepart/config"] + [f"/api/{n}/reset" for n in RESETTABLE] + [f"/api/{n}/decide" for n in DECIDABLE]
            if path not in allowed:
                return self.send(404, {"error": "brak"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self.send(413, {"error": "zła wielkość zapytania"})
            try:
                body = json.loads(self.rfile.read(n))
            except (ValueError, UnicodeDecodeError):
                return self.send(400, {"error": "zły JSON"})
            name = path.split("/")[2]
            self.send(*(app.reset(body, name) if path.endswith("/reset") else app.decide(body, name) if path.endswith("/decide")
                        else app.update(body)))

        def log_message(self, fmt, *args):  # bez hasel i tresci zapytan w logach
            sys.stderr.write(f"{self.log_date_time_string()} {self.command} {self.path.split('?')[0]}\n")
    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="paper_trading")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--max-stake", type=float, default=float(os.environ.get("LIVE_MAX_STAKE") or 20))
    a = ap.parse_args()
    app = ConfigApp(Path(a.dir), os.environ.get("LIVE_CONFIG_PASSWORD", ""), a.max_stake)
    print(f"liveconfig: port {a.port}, zapis {'wlaczony' if app.enabled else 'WYLACZONY (brak LIVE_CONFIG_PASSWORD)'}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", a.port), handler(app)).serve_forever()


if __name__ == "__main__":
    main()
