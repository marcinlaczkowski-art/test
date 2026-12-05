"""
Transakcje monet na zywo z wezla Solany (Helius, WebSocket logsSubscribe na adres monety) - zamiast odpytywania API pump.fun.

  * Obserwowane monety: kazda moneta, o ktora bot zapyta (GET /trades/{chain}/{mint}, ten sam format co pump.fun) - przez
    --watch-idle-s od ostatniego pytania; oraz kazda migracja z darmowego strumienia PumpPortal (subscribeMigration) - przez
    --migration-watch-s od migracji (transakcje od pierwszej sekundy po migracji).
  * Dla kazdej obserwowanej monety jedna subskrypcja logsSubscribe {"mentions": [mint]}; z logow programu ("Program data")
    odczytujemy zdarzenia: pump.fun TradeEvent (krzywa) i PumpSwap BuyEvent / SellEvent (po migracji): portfel, kupno/sprzedaz,
    ilosc tokenow, SOL, czas, pula. Sprawdzone na serwerze 4.12: 98 ze 100 transakcji zgodnych z API pump.fun.
  * Historia sprzed subskrypcji: raz z API pump.fun (przez posrednika, ?_nofeed=1), potem tylko zdarzenia z wezla.
  * Kontrola: przy kazdym ponownym pobraniu historii porownujemy transakcje z wezla z API (kierunek, portfel, SOL) - wynik w /_stats
    (match). Posrednik (tools/pf_proxy.py) bierze transakcje z tej uslugi tylko, gdy zgodnosc >= 90% (albo jeszcze za malo danych).

  python tools/chain_feed.py --port 8096 --pf http://pfproxy:8095
"""
import argparse
import base64
import collections
import json
import os
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.price_stream import WS, b58encode  # noqa: E402

WSOL = "So11111111111111111111111111111111111111112"
CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
EV_PUMP, EV_BUY, EV_SELL = bytes.fromhex("bddb7fd34ee661ee"), bytes.fromhex("67f4521f2cf57777"), bytes.fromhex("3e2f370aa503dc2a")
PUMPPORTAL = "wss://pumpportal.fun/api/data"


OWN_VENUES = ("pump", "pump_amm")  # gieldy, ktorych zdarzenia odczytujemy z wezla
FOREIGN_S = 3600.0  # monety z innych gield - tyle s bez obserwacji (potem ponowne sprawdzenie, np. po migracji)


def decode_event(raw):
    """Zdarzenie z 'Program data' -> dict (venue, side, user, tok_raw, lamports, ts, pool, mint) albo None."""
    head = raw[:8]
    if head == EV_PUMP and len(raw) >= 97:
        sol, tok = struct.unpack_from("<QQ", raw, 40)
        return {"venue": "pump", "mint": b58encode(raw[8:40]), "side": "buy" if raw[56] == 1 else "sell", "user": b58encode(raw[57:89]),
                "tok_raw": tok, "lamports": sol, "ts": struct.unpack_from("<q", raw, 89)[0], "pool": None}
    if head in (EV_BUY, EV_SELL) and len(raw) >= 184:
        ts, base = struct.unpack_from("<qQ", raw, 8)
        q = struct.unpack_from("<Q", raw, 112)[0]  # buy: user_quote_amount_in, sell: user_quote_amount_out (SOL uzytkownika)
        return {"venue": "pump_amm", "mint": None, "side": "buy" if head == EV_BUY else "sell", "user": b58encode(raw[152:184]),
                "tok_raw": base, "lamports": q, "ts": ts, "pool": b58encode(raw[120:152]),
                "u64": list(struct.unpack_from("<13Q", raw, 16)), "len": len(raw)}  # diagnostyka: pola 16..112
    return None


def to_trade(e, sig, idx, sol_usd, quote=None):
    """Zdarzenie -> transakcja w formacie API pump.fun (pola uzywane przez boty). quote: waluta puli PumpSwap, gdy nie SOL
    ({"id", "decimals", "sol_per_unit"} z historii API) - kwota z logu jest wtedy w tej walucie i przeliczana na SOL."""
    q_raw, q_id, q_dec = e["lamports"], WSOL, 9
    if quote and quote.get("id") not in (None, WSOL) and e["venue"] == "pump_amm":
        q_id, q_dec = quote["id"], quote["decimals"]
        e = {**e, "lamports": int(q_raw / 10 ** q_dec * quote["sol_per_unit"] * 1e9)}
    sol = e["lamports"] / 1e9
    tok = e["tok_raw"] / 1e6
    usd = sol * sol_usd if sol_usd else 0.0
    return {"txId": sig, "legIndex": 0, "eventIndex": idx, "blockTimeMs": int(e["ts"]) * 1000, "side": e["side"], "kind": "swap",
            "venue": e["venue"], "pool": {"address": e["pool"]} if e["pool"] else None, "trader": {"address": e["user"]},
            "baseAmount": {"raw": str(e["tok_raw"]), "decimals": 6}, "quoteAmount": {"raw": str(q_raw), "decimals": q_dec},
            "quote": {"id": q_id, "decimals": q_dec}, "valueNative": f"{sol:.9f}", "valueUsd": f"{usd:.6f}",
            "priceUsd": f"{usd / tok:.12g}" if tok > 0 and usd else None, "src": "chain",
            **({"_u64": e["u64"], "_len": e["len"]} if "u64" in e else {})}


class Feed:
    def __init__(self, ws_url, pf_base, idle_s=600.0, mig_s=900.0, max_watch=150, clock=time.time, http=None):
        self.ws_url, self.pf_base = ws_url, pf_base.rstrip("/")
        self.idle_s, self.mig_s, self.max_watch = idle_s, mig_s, max_watch
        self.clock = clock
        self.http = http or self.http_json
        self.lock = threading.Lock()
        self.watch = {}  # mint -> stan
        self.foreign = {}  # mint -> czas: monety handlowane na innych gieldach (bez obserwacji)
        self.subs = {}  # id subskrypcji wezla -> mint
        self.ops = collections.deque()  # ("sub", mint) / ("unsub", sub_id) - wykonywane w watku WebSocket
        self.sol_usd = 0.0
        self.reseed_s = 900.0  # ponowne pobranie historii (kontrola zgodnosci) - rzadko, zeby nie obciazac pump.fun
        self.recent = collections.deque(maxlen=200)
        self.new_tokens = collections.deque(maxlen=20000)  # starty z PumpPortal (subscribeNewToken): nazwa, ticker, uri - dla mlmeme
        self.migrations = collections.deque(maxlen=500)  # migracje z PumpPortal: {"mint", "ts", "sig"} - dla Bota V3 (okno 2-8 s)  # ostatnie porownania z API (1 = zgodna) - o zaufaniu decyduje biezaca zgodnosc
        self.st = {"requests": 0, "served": 0, "seeded": 0, "events": 0, "trades": 0, "unknown_pool": 0, "migrations": 0,
                   "reconnects": 0, "match_ok": 0, "match_n": 0, "mismatch_by": {}, "mismatch": [], "since": int(clock())}

    @staticmethod
    def http_json(url, timeout=15):
        try:
            req = urllib.request.Request(url, headers={"accept": "application/json", "User-Agent": "research-client"})
            return json.load(urllib.request.urlopen(req, timeout=timeout))
        except Exception:  # noqa: BLE001
            return None

    # --- obserwowane monety
    def ensure(self, mint, until=None):
        """Dodaje monete do obserwowanych (subskrypcja w watku WS). Zwraca stan."""
        with self.lock:
            w = self.watch.get(mint)
            if not w:
                if len(self.watch) >= self.max_watch:  # limit - najdawniej pytana wypada
                    old = min(self.watch, key=lambda m: self.watch[m]["last_req"])
                    self.drop(old)
                w = self.watch[mint] = {"since": self.clock(), "last_req": self.clock(), "until": until or 0, "trades": {}, "seeded": 0.0,
                                        "pool": None, "sub": None}
                self.ops.append(("sub", mint))
            if until:
                w["until"] = max(w["until"], until)
            return w

    def drop(self, mint):
        w = self.watch.pop(mint, None)
        if w and w["sub"] is not None:
            self.ops.append(("unsub", w["sub"]))
            self.subs.pop(w["sub"], None)

    def expire(self):
        now = self.clock()
        with self.lock:
            for m in [m for m, w in self.watch.items() if now - w["last_req"] > self.idle_s and now > w["until"]]:
                self.drop(m)

    def seed(self, mint, w):
        """Historia z API pump.fun (przez posrednika, bez petli do tej uslugi) + kontrola zgodnosci z transakcjami z wezla."""
        j = self.http(f"{self.pf_base}/trades/{CHAIN}/{mint}?limit=100&_nofeed=1")
        rows = (j or {}).get("trades") if isinstance(j, dict) else None
        if rows is None:
            return False
        venues = [t.get("venue") for t in rows[:20] if t.get("venue")]
        if venues and venues[0] not in OWN_VENUES:
            # moneta handlowana na innej gieldzie (Meteora, Raydium...) - zdarzen tych gield nie odczytujemy, a obce zdarzenie PumpSwap
            # z trasy przez kilka pul (np. SOL -> inna moneta -> ta moneta) dawalo falszywa cene (Rings 5.12: -60%) -> pytamy pump.fun
            with self.lock:
                w["foreign"] = venues[0]
                self.foreign[mint] = self.clock()
                self.drop(mint)
                if len(self.foreign) > 5000:
                    self.foreign = {m: t for m, t in self.foreign.items() if self.clock() - t < FOREIGN_S}
                self.st["foreign"] = self.st.get("foreign", 0) + 1
            return False
        with self.lock:
            ok = n = 0
            usd_sol, core_ok = [], []
            for t in rows:
                key = (t.get("txId"), int(t.get("eventIndex") or 0))
                mine = next((x for k, x in w["trades"].items() if k[0] == t.get("txId")), None)
                if mine and mine.get("src") != "chain":
                    continue  # juz z poprzedniego pobrania historii
                if mine:
                    n += 1
                    sol_api = float(t.get("valueNative") or 0)
                    bad = [f for f, good in (("side", mine["side"] == t.get("side")),
                                             ("trader", mine["trader"]["address"] == (t.get("trader") or {}).get("address")),
                                             ("sol", abs(float(mine["valueNative"]) - sol_api) <= max(0.05 * sol_api, 1e-4))) if not good]
                    ok += not bad
                    core_ok.append(not (set(bad) & {"side", "sol"}))  # portfel bywa inny przy zakupach przez posrednika (API: wspolny adres)
                    for f in bad:
                        self.st["mismatch_by"][f] = self.st["mismatch_by"].get(f, 0) + 1
                    if bad:
                        self.st["mismatch"] = ([{"venue": t.get("venue"), "fields": bad, "sig": (t.get("txId") or "")[:16],
                                                 "api": [t.get("side"), ((t.get("trader") or {}).get("address") or "")[:8], round(sol_api, 4)],
                                                 "chain": [mine["side"], mine["trader"]["address"][:8], round(float(mine["valueNative"]), 4)],
                                                 "api_tok": (t.get("baseAmount") or {}).get("raw"), "u64": mine.get("_u64"), "len": mine.get("_len")}]
                                               + self.st["mismatch"])[:8]
                else:
                    w["trades"].setdefault(key, t)
                if t.get("venue") == "pump_amm" and (t.get("pool") or {}).get("address") and not w["pool"]:
                    w["pool"] = t["pool"]["address"]
                qt = t.get("quote") or {}
                if t.get("venue") == "pump_amm" and qt.get("id") and qt["id"] != WSOL:  # pula w innej walucie niz SOL
                    try:
                        units = int((t.get("quoteAmount") or {})["raw"]) / 10 ** int(qt.get("decimals") or 0)
                        if units > 0 and float(t.get("valueNative") or 0) > 0:
                            w.setdefault("q_rates", []).append(float(t["valueNative"]) / units)
                            w["quote"] = {"id": qt["id"], "decimals": int(qt.get("decimals") or 0)}
                    except (KeyError, TypeError, ValueError):
                        pass
                try:
                    if float(t.get("valueNative") or 0) > 0.01 and float(t.get("valueUsd") or 0) > 0:
                        usd_sol.append(float(t["valueUsd"]) / float(t["valueNative"]))
                except (TypeError, ValueError):
                    pass
            if usd_sol:
                usd_sol.sort()
                self.sol_usd = usd_sol[len(usd_sol) // 2]
            if w.get("quote") and w.get("q_rates"):
                r = sorted(w["q_rates"][-50:])
                w["quote"]["sol_per_unit"] = r[len(r) // 2]
                self.st["quote_pools"] = self.st.get("quote_pools", 0) + 1
                for k, x in list(w["trades"].items()):  # transakcje z wezla zapisane jako SOL, zanim waluta puli byla znana
                    if x.get("src") == "chain" and x["venue"] == "pump_amm" and x["quote"]["id"] == WSOL:
                        e = {"venue": "pump_amm", "side": x["side"], "user": x["trader"]["address"], "tok_raw": int(x["baseAmount"]["raw"]),
                             "lamports": int(x["quoteAmount"]["raw"]), "ts": x["blockTimeMs"] // 1000, "pool": (x.get("pool") or {}).get("address")}
                        w["trades"][k] = to_trade(e, x["txId"], x["eventIndex"], self.sol_usd, w["quote"])
            self.st["match_ok"] += ok
            self.st["match_n"] += n
            self.recent.extend(1 if c else 0 for c in core_ok)
            w["seeded"] = self.clock()
            self.st["seeded"] += 1
        return True

    def trusted(self):
        n = len(self.recent)
        return n < 30 or sum(self.recent) / n >= 0.9

    def request(self, mint, limit=100):
        """Transakcje monety (najnowsze pierwsze) w formacie pump.fun albo None (brak danych - posrednik pyta pump.fun)."""
        self.st["requests"] += 1
        with self.lock:
            if self.clock() - self.foreign.get(mint, -1e18) < FOREIGN_S:
                return None  # inna gielda - posrednik pyta pump.fun (bez obserwacji i bez pobierania historii)
        w = self.ensure(mint)
        with self.lock:
            if w.get("foreign"):
                self.foreign[mint] = self.clock()
                self.drop(mint)
                return None
            w["last_req"] = self.clock()
            need_seed = not w["seeded"] or self.clock() - w["seeded"] > self.reseed_s
        if need_seed and not self.seed(mint, w):
            return None
        with self.lock:
            rows = sorted(w["trades"].values(), key=lambda t: (t["blockTimeMs"], int(t.get("eventIndex") or 0)), reverse=True)
        self.st["served"] += 1
        return {"trades": rows[:limit], "source": "chain"}

    # --- zdarzenia z wezla
    def on_logs(self, mint, sig, logs, err=None):
        if err or not mint:
            return
        with self.lock:
            w = self.watch.get(mint)
            if not w:
                return
            idx = 0
            for line in logs or []:
                if not line.startswith("Program data: "):
                    continue
                try:
                    e = decode_event(base64.b64decode(line[14:]))
                except Exception:  # noqa: BLE001
                    e = None
                if not e:
                    continue
                if e["venue"] == "pump" and e["mint"] != mint:
                    continue
                if e["venue"] == "pump_amm":
                    if w["pool"] and e["pool"] != w["pool"]:
                        self.st["unknown_pool"] += 1  # inna pula w tej samej transakcji (np. trasa przez kilka pul)
                        continue
                    w["pool"] = w["pool"] or e["pool"]
                self.st["events"] += 1
                key = (sig, idx)
                if key not in w["trades"]:
                    q = w.get("quote")
                    if e["venue"] == "pump_amm" and q and "sol_per_unit" not in q:
                        idx += 1
                        continue  # waluta puli znana, przelicznik jeszcze nie - bez blednej kwoty
                    w["trades"][key] = to_trade(e, sig, idx, self.sol_usd, q)
                    self.st["trades"] += 1
                idx += 1
            if len(w["trades"]) > 3000:
                keep = sorted(w["trades"].items(), key=lambda kv: kv[1]["blockTimeMs"])[-2000:]
                w["trades"] = dict(keep)

    def handle(self, msg):
        """Jedna wiadomosc z wezla (odpowiedz na subskrypcje albo powiadomienie)."""
        j = json.loads(msg)
        if "id" in j and isinstance(j.get("id"), str) and j["id"].startswith("sub:"):
            mint = j["id"][4:]
            with self.lock:
                w = self.watch.get(mint)
                if "result" in j and w is not None:
                    w["sub"] = j["result"]
                    self.subs[j["result"]] = mint
            return
        p = j.get("params") or {}
        v = (p.get("result") or {}).get("value") or {}
        self.on_logs(self.subs.get(p.get("subscription")), v.get("signature"), v.get("logs"), v.get("err"))

    def ws_loop(self, stop=None):
        while not (stop and stop.is_set()):
            try:
                ws = WS(self.ws_url)
                with self.lock:  # po (ponownym) polaczeniu: subskrypcje od nowa
                    self.subs.clear()
                    for m, w in self.watch.items():
                        w["sub"] = None
                    self.ops = collections.deque(("sub", m) for m in self.watch)
                last_exp = 0.0
                while not (stop and stop.is_set()):
                    while self.ops:
                        op, arg = self.ops.popleft()
                        if op == "sub":
                            ws.send({"jsonrpc": "2.0", "id": f"sub:{arg}", "method": "logsSubscribe",
                                     "params": [{"mentions": [arg]}, {"commitment": "confirmed"}]})
                        else:
                            ws.send({"jsonrpc": "2.0", "id": "unsub", "method": "logsUnsubscribe", "params": [arg]})
                    m = ws.recv(0.5)
                    if m:
                        self.handle(m)
                    if self.clock() - last_exp > 30:
                        last_exp = self.clock()
                        self.expire()
            except Exception as e:  # noqa: BLE001
                self.st["reconnects"] += 1
                print(f"chain_feed: polaczenie z wezlem: {type(e).__name__}: {str(e)[:120]}", flush=True)
                time.sleep(3)

    def pp_loop(self, stop=None):
        """Migracje z darmowego strumienia PumpPortal -> obserwacja od pierwszej sekundy."""
        while not (stop and stop.is_set()):
            try:
                ws = WS(PUMPPORTAL)
                ws.send({"method": "subscribeMigration"})
                ws.send({"method": "subscribeNewToken"})  # to samo polaczenie (PumpPortal: jedno polaczenie na klienta)
                while not (stop and stop.is_set()):
                    m = ws.recv(1.0)
                    if not m:
                        continue
                    j = json.loads(m)
                    mint = j.get("mint")
                    if mint and j.get("txType") == "create":  # start (ma tez pole pool = "pump" - to nie migracja)
                        self.st["new_tokens"] = self.st.get("new_tokens", 0) + 1
                        with self.lock:
                            self.new_tokens.append({"mint": mint, "ts": round(self.clock(), 3), "name": j.get("name"), "symbol": j.get("symbol"),
                                                    "uri": j.get("uri"), "creator": j.get("traderPublicKey"), "curve": j.get("bondingCurveKey"),
                                                    "sol": j.get("solAmount"), "mcap_sol": j.get("marketCapSol"), "pool": j.get("pool"),
                                                    "sig": j.get("signature")})
                        continue
                    if mint and j.get("txType") == "migrate" or (mint and j.get("pool")):
                        self.st["migrations"] += 1
                        self.ensure(mint, until=self.clock() + self.mig_s)
                        with self.lock:
                            self.migrations.append({"mint": mint, "ts": round(self.clock(), 2), "sig": j.get("signature")})
            except Exception as e:  # noqa: BLE001
                print(f"chain_feed: PumpPortal: {type(e).__name__}: {str(e)[:120]}", flush=True)
                time.sleep(5)

    def stats(self):
        with self.lock:
            n = self.st["match_n"]
            return {**self.st, "watched": len(self.watch), "subscribed": len(self.subs), "sol_usd": round(self.sol_usd, 2),
                    "match": round(self.st["match_ok"] / n, 3) if n else None,
                    "match_recent": round(sum(self.recent) / len(self.recent), 3) if self.recent else None, "trusted": self.trusted()}


def handler(feed):
    class H(BaseHTTPRequestHandler):
        server_version = "chainfeed"

        def do_GET(self):  # noqa: N802
            u = urllib.parse.urlsplit(self.path)
            parts = u.path.strip("/").split("/")
            code, obj = 404, {"error": "brak"}
            if u.path == "/_stats":
                code, obj = 200, feed.stats()
            elif u.path == "/migrations":
                try:
                    since = float(dict(urllib.parse.parse_qsl(u.query)).get("since", 0))
                except ValueError:
                    since = 0.0
                with feed.lock:
                    code, obj = 200, {"migrations": [m for m in feed.migrations if m["ts"] > since]}
            elif u.path == "/new_tokens":
                try:
                    since = float(dict(urllib.parse.parse_qsl(u.query)).get("since", 0))
                except ValueError:
                    since = 0.0
                with feed.lock:
                    code, obj = 200, {"tokens": [t for t in feed.new_tokens if t["ts"] > since][:5000]}
            elif len(parts) == 3 and parts[0] == "trades" and parts[1] == CHAIN:
                q = dict(urllib.parse.parse_qsl(u.query))
                try:
                    lim = max(1, min(int(q.get("limit", 100)), 1000))
                except ValueError:
                    lim = 100
                if not feed.trusted():
                    code, obj = 503, {"error": "zgodnosc z API ponizej 90% - nie uzywac"}
                else:
                    r = feed.request(parts[2], lim)
                    code, obj = (200, r) if r is not None else (503, {"error": "brak danych"})
            body = json.dumps(obj).encode()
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
    ap.add_argument("--port", type=int, default=8096)
    ap.add_argument("--pf", default=os.environ.get("PF_BASE") or "https://frontend-api-v3.pump.fun", help="historia transakcji (posrednik)")
    ap.add_argument("--watch-idle-s", type=float, default=600.0)
    ap.add_argument("--migration-watch-s", type=float, default=900.0)
    ap.add_argument("--max-watch", type=int, default=150)
    a = ap.parse_args()
    rpc = os.environ.get("SOLANA_RPC") or ""
    if not rpc:
        sys.exit("chain_feed: brak SOLANA_RPC (wezel z WebSocket, np. Helius)")
    ws_url = rpc.replace("https://", "wss://").replace("http://", "ws://")
    feed = Feed(ws_url, a.pf, a.watch_idle_s, a.migration_watch_s, a.max_watch)
    threading.Thread(target=feed.ws_loop, daemon=True).start()
    threading.Thread(target=feed.pp_loop, daemon=True).start()
    print(f"chain_feed: port {a.port}, wezel {urllib.parse.urlsplit(ws_url).hostname}, do {a.max_watch} monet", flush=True)
    ThreadingHTTPServer(("0.0.0.0", a.port), handler(feed)).serve_forever()


if __name__ == "__main__":
    main()
