"""
Wspolny posrednik do API pump.fun (frontend-api-v3) dla wszystkich botow na serwerze.

Boty z PF_BASE=http://pfproxy:8095 pytaja posrednika zamiast pump.fun. Posrednik:
  * pamieta odpowiedzi krotko (listy 3 s, transakcje 1,5 s, swiece 10 s, inne 5 s) - ta sama moneta pobierana przez kilka botow
    w tej samej chwili idzie do pump.fun raz; rownoczesne identyczne zapytania czekaja na jedna odpowiedz,
  * pilnuje jednego tempa dla calego serwera (--rate zapytan/s, z zapasem --burst) - zamiast kazdy bot osobno trafiac na limit,
  * po odmowie 429 zwalnia na --cooldown-s s i oddaje ostatnia znana odpowiedz (do --stale-s s), a gdy jej nie ma - kod 503
    (bot traktuje to jak brak danych w tym cyklu i nie czeka).
GET /_stats -> liczniki (zapytania, z pamieci, do pump.fun, odmowy 429, bledy, czekanie na limit).

  python tools/pf_proxy.py --port 8095
"""
import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

UPSTREAM = "https://frontend-api-v3.pump.fun"
TTL = (("/coins/boards/", 3.0), ("/trades/", 1.5), ("/candles/", 10.0))
DEFAULT_TTL = 5.0


def cache_key(path):
    """Klucz pamieci: sciezka + parametry bez 'to' (swiece maja w adresie biezacy czas)."""
    u = urlsplit(path)
    q = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k not in ("to", "_nofeed")]
    return u.path + ("?" + urlencode(sorted(q)) if q else "")


class Proxy:
    def __init__(self, rate=4.0, burst=8, cooldown_s=20.0, stale_s=60.0, fetch=None, clock=time.time, sleep=time.sleep, feed=None):
        self.rate, self.burst, self.cooldown_s, self.stale_s = rate, burst, cooldown_s, stale_s
        self.fetch = fetch or self.http_fetch
        self.clock, self.sleep = clock, sleep
        self.cache, self.inflight = {}, {}
        self.lock = threading.Lock()
        self.tokens, self.t_tokens = float(burst), clock()
        self.cool_until = 0.0
        self.feed = feed  # tools/chain_feed.py: transakcje z wezla Solany zamiast pump.fun (gdy zgodne z API)
        self.st = {"requests": 0, "hits": 0, "upstream": 0, "r429": 0, "errors": 0, "stale": 0, "unavailable": 0, "wait_s": 0.0,
                   "feed": 0, "feed_miss": 0, "since": int(clock())}

    @staticmethod
    def http_fetch(path):
        """(kod, tresc bajty)."""
        req = urllib.request.Request(UPSTREAM + path, headers={"accept": "application/json", "User-Agent": "research-client"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""
        except Exception:  # noqa: BLE001
            return 599, b""

    def take_token(self, max_wait=2.0):
        """Zgoda na zapytanie do pump.fun wg wspolnego tempa; False = przekroczylby czas czekania albo trwa przerwa po 429."""
        waited = 0.0
        while True:
            with self.lock:
                now = self.clock()
                if now < self.cool_until:
                    return False
                rate = self.rate / 2 if now < self.cool_until + 60 else self.rate  # minute po przerwie wolniej
                self.tokens = min(self.burst, self.tokens + (now - self.t_tokens) * rate)
                self.t_tokens = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    self.st["wait_s"] += waited
                    return True
                need = (1 - self.tokens) / rate
            if waited + need > max_wait:
                return False
            self.sleep(need)
            waited += need

    def feed_get(self, path):
        """Transakcje z uslugi wezla (chain_feed) albo None."""
        try:
            with urllib.request.urlopen(self.feed + path, timeout=5) as r:
                return r.read() if r.status == 200 else None
        except Exception:  # noqa: BLE001
            return None

    def get(self, path):
        """(kod, tresc) dla sciezki pump.fun (np. /trades/...?limit=100)."""
        if self.feed and path.startswith("/trades/") and "_nofeed" not in path:
            body = self.feed_get(path)
            with self.lock:
                self.st["feed" if body else "feed_miss"] += 1
            if body:
                return 200, body
        if "_nofeed" in path:  # zapytanie samej uslugi wezla - do pump.fun, bez parametru
            u = urlsplit(path)
            path = u.path + ("?" + urlencode([(k, v) for k, v in parse_qsl(u.query) if k != "_nofeed"]) if u.query else "")
        key = cache_key(path)
        ttl = next((t for k, t in TTL if k in key), DEFAULT_TTL)
        with self.lock:
            self.st["requests"] += 1
            hit = self.cache.get(key)
            if hit and self.clock() - hit[0] < ttl:
                self.st["hits"] += 1
                return 200, hit[1]
            ev = self.inflight.get(key)
            owner = ev is None
            if owner:
                ev = self.inflight[key] = threading.Event()
        if not owner:  # to samo zapytanie juz idzie do pump.fun - czekamy na jego wynik
            ev.wait(20)
            with self.lock:
                hit = self.cache.get(key)
                if hit and self.clock() - hit[0] < max(ttl, 20):
                    self.st["hits"] += 1
                    return 200, hit[1]
            return self.fallback(key)
        try:
            if not self.take_token():
                return self.fallback(key)
            code, body = self.fetch(path)
            with self.lock:
                self.st["upstream"] += 1
                if code == 200:
                    self.cache[key] = (self.clock(), body)
                    if len(self.cache) > 5000:
                        now = self.clock()
                        self.cache = {k: v for k, v in self.cache.items() if now - v[0] < self.stale_s}
                    return 200, body
                if code == 429:
                    self.st["r429"] += 1
                    self.cool_until = self.clock() + self.cooldown_s
                else:
                    self.st["errors"] += 1
            if code == 429 or code >= 500:
                return self.fallback(key)
            return code, body
        finally:
            with self.lock:
                self.inflight.pop(key, None)
            ev.set()

    def fallback(self, key):
        with self.lock:
            hit = self.cache.get(key)
            if hit and self.clock() - hit[0] < self.stale_s:
                self.st["stale"] += 1
                return 200, hit[1]
            self.st["unavailable"] += 1
        return 503, b'{"error":"pump.fun chwilowo niedostepny (limit)"}'

    def stats(self):
        with self.lock:
            return {**self.st, "wait_s": round(self.st["wait_s"], 1), "cache": len(self.cache),
                    "cooldown_left_s": max(0, round(self.cool_until - self.clock(), 1))}


def handler(px):
    class H(BaseHTTPRequestHandler):
        server_version = "pfproxy"

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/_stats"):
                code, body = 200, json.dumps(px.stats()).encode()
            elif not self.path.startswith(("/coins", "/trades/", "/candles/")):
                code, body = 404, b'{"error":"brak"}'
            else:
                code, body = px.get(self.path)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass
    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8095)
    ap.add_argument("--rate", type=float, default=4.0, help="zapytan do pump.fun na sekunde (caly serwer)")
    ap.add_argument("--burst", type=int, default=8)
    ap.add_argument("--cooldown-s", type=float, default=20.0, help="przerwa po odmowie 429")
    ap.add_argument("--stale-s", type=float, default=60.0, help="jak dlugo mozna oddac ostatnia znana odpowiedz")
    ap.add_argument("--feed", default=None, help="adres tools/chain_feed.py - transakcje z wezla Solany (np. http://chainfeed:8096)")
    a = ap.parse_args()
    px = Proxy(a.rate, a.burst, a.cooldown_s, a.stale_s, feed=a.feed)
    print(f"pfproxy: port {a.port}, {a.rate:g} zapytan/s do pump.fun", flush=True)
    ThreadingHTTPServer(("0.0.0.0", a.port), handler(px)).serve_forever()


if __name__ == "__main__":
    sys.exit(main())
