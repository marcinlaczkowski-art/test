"""
Strumien cen co ~1 s dla OBSERWOWANYCH monet Solana (tylko odczyt, bez kluczy portfela, bez transakcji).

Zamiast odpytywac API (ryzyko blokady) subskrybujemy przez WebSocket wezla Solany (accountSubscribe) konta,
z ktorych wynika cena - wezel sam wysyla zmiane po kazdej transakcji:
  * moneta na krzywej pump.fun (przed migracja): konto krzywej (virtual_sol / virtual_token),
  * moneta po migracji na PumpSwap: dwa konta rezerw puli (SOL / tokeny).
Cena w USD = cena w SOL x kurs SOL (Jupiter, co --sol-every s).

Ktore monety: obserwowane przez boty (watch w *_summary.json, np. swieze monety PumpSwap) i otwarte pozycje botow z BOTS - tylko Solana; monety z sieci EVM zostaja przy cenach z API pump.fun.

Wynik (katalog --dir):
  stream_prices.json            - ostatnia cena kazdej monety (boty biora ja zamiast API, gdy swieza),
  ticks/RRRR-MM-DD/{mint}.csv   - kazda zmiana ceny: ts_ms,price_usd,price_sol,liq_sol,src (do odtwarzania strategii),
  stream_accounts.json          - zapamietane adresy krzywych i pul.
Wezel: domyslnie publiczny (api.mainnet-beta.solana.com - tworcy odradzaja go do stalej pracy); pewniejszy darmowy
plan Helius: zmienne SOLANA_WS i SOLANA_RPC z adresem zawierajacym klucz (nie zapisujemy go w repozytorium).

  python tools/price_stream.py --dir paper_trading
"""
import argparse
import base64
import hashlib
import json
import os
import shutil
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.operator_tracker import log  # noqa: E402

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
DAMM_PROGRAM = "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG"  # Meteora DAMM v2 (pule monet z launchpadow Meteora po migracji)
WSOL = "So11111111111111111111111111111111111111112"
SOL_PREFIX = "solana:"
BOTS = ("livepart", "realpaper", "realpaper2", "realpaper3", "realhub", "realpump", "reallate", "real2min", "v3sim", "v3sim2", "v3sim50")  # boty papierowe wylaczone 2.12 wieczorem
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

# ---------------------------------------------------------------- adresy (czyste funkcje)


def b58decode(s):
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def b58encode(b):
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


_P = 2 ** 255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def on_curve(b):
    """Czy 32 bajty to punkt krzywej ed25519 (adres PDA nie moze nim byc)."""
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    u, v = (y * y - 1) % _P, (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0:
        return True
    return pow(x2, (_P - 1) // 2, _P) == 1


def find_pda(seeds, program):
    prog = b58decode(program)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + prog + b"ProgramDerivedAddress").digest()
        if not on_curve(h):
            return b58encode(h)
    raise ValueError("brak PDA")


def bonding_curve_address(mint):
    return find_pda([b"bonding-curve", b58decode(mint)], PUMP_PROGRAM)


# ---------------------------------------------------------------- dekodowanie kont (czyste funkcje)


CURVE_SIZE = 206  # rozmiar konta krzywej pump.fun (sprawdzone na zywo, grudzien 2026)


def decode_curve(data):
    """Konto krzywej pump.fun -> (virtual_token, virtual_sol, complete)."""
    if len(data) < 49:
        return None
    vt, vs = struct.unpack_from("<QQ", data, 8)
    return vt, vs, bool(data[48])


def curve_price_sol(vt, vs, dec=6):
    return (vs / 1e9) / (vt / 10 ** dec) if vt else None


def decode_pool(data):
    """Konto puli PumpSwap -> {base_mint, quote_mint, base_vault, quote_vault}."""
    if len(data) < 11 + 6 * 32:
        return None
    o, out = 11, {}
    for k in ("creator", "base_mint", "quote_mint", "lp_mint", "base_vault", "quote_vault"):
        out[k] = b58encode(data[o:o + 32])
        o += 32
    return out


def decode_damm(data):
    """Konto puli Meteora DAMM v2 -> {token_a_mint, token_b_mint, a_vault, b_vault, liquidity, sqrt_price}.
    Uklad sprawdzony na zywych pulach (cena z sqrt_price zgodna z wycena Jupitera): mint A @168, mint B @200, skarbce @232/@264,
    liquidity u128 @360, sqrt_min/max_price @424/@440 (stale programu), sqrt_price u128 @456 (Q64.64)."""
    if len(data) < 472:
        return None
    return {"token_a_mint": b58encode(data[168:200]), "token_b_mint": b58encode(data[200:232]),
            "a_vault": b58encode(data[232:264]), "b_vault": b58encode(data[264:296]),
            "liquidity": int.from_bytes(data[360:376], "little"), "sqrt_price": int.from_bytes(data[456:472], "little")}


def damm_price_sol(sqrt_price, dec=6):
    """Cena tokena A w SOL (token B = SOL, 9 miejsc) z sqrt_price Q64.64."""
    return (sqrt_price / 2 ** 64) ** 2 * 10 ** dec / 1e9 if sqrt_price else None


def token_amount(data):
    """Konto tokenow SPL -> surowa ilosc (u64 po mint i wlascicielu)."""
    return struct.unpack_from("<Q", data, 64)[0] if len(data) >= 72 else None


# ---------------------------------------------------------------- lista obserwowanych


def watchlist(d, now=None):
    """Monety Solana do sledzenia: mlode z listy Popularne + otwarte pozycje botow. -> {mint: info}"""
    out = {}
    for bot in BOTS:
        try:
            s = json.loads((d / f"{bot}_summary.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for w in s.get("watch") or []:
            if str(w.get("chain", "")).startswith(SOL_PREFIX):
                out.setdefault(w["mint"], {"symbol": w.get("symbol"), "why": "lista Popularne"}).update(
                    {k: w[k] for k in ("bonding_curve", "complete", "pool", "dec") if w.get(k) is not None})
        for st in s.get("strategies") or []:
            for p in st.get("open") or []:
                if str(p.get("chain", "")).startswith(SOL_PREFIX):
                    out.setdefault(p["mint"], {"symbol": p.get("symbol")})["why"] = "otwarta pozycja"
    return out


# ---------------------------------------------------------------- WebSocket (stdlib)


class WS:
    def __init__(self, url, timeout=15):
        u = urllib.parse.urlsplit(url)
        port = u.port or (443 if u.scheme == "wss" else 80)
        raw = socket.create_connection((u.hostname, port), timeout=timeout)
        self.s = ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname) if u.scheme == "wss" else raw
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: research-client\r\n\r\n").encode())
        hdr = b""
        while b"\r\n\r\n" not in hdr:
            c = self.s.recv(1)
            if not c:
                raise ConnectionError("brak odpowiedzi")
            hdr += c
        if b" 101 " not in hdr.split(b"\r\n")[0]:
            raise ConnectionError(hdr.split(b"\r\n")[0].decode(errors="replace"))
        self.buf = b""

    def _send(self, op, data):
        mask, n = os.urandom(4), len(data)
        head = bytes([0x80 | op])
        head += bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def send(self, obj):
        self._send(1, json.dumps(obj).encode())

    def _exact(self, n):
        while len(self.buf) < n:
            c = self.s.recv(65536)
            if not c:
                raise ConnectionError("polaczenie urwane (TCP)")
            self.buf += c
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self, timeout=1.0):
        """Jedna wiadomosc tekstowa (z obsluga ping i fragmentacji) albo None po czasie."""
        self.s.settimeout(timeout)
        msg = b""
        while True:
            try:
                h = self._exact(2)
            except (socket.timeout, TimeoutError):
                return None
            self.s.settimeout(30)
            fin, op, n = h[0] & 0x80, h[0] & 0x0F, h[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8))[0]
            data = self._exact(n)
            if op == 9:
                self._send(10, data)
                continue
            if op == 8:
                code = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else None
                raise ConnectionError(f"serwer zamknal polaczenie (kod {code}: {data[2:].decode(errors='replace')[:80]})")
            if op in (0, 1):
                msg += data
                if fin:
                    return msg.decode("utf-8", errors="replace")

    def close(self):
        try:
            self._send(8, b"")
            self.s.close()
        except OSError:
            pass


# ---------------------------------------------------------------- strumien


class PriceStream:
    def __init__(self, d, a, http=None):
        self.dir, self.a = d, a
        self.http = http or self.http_json
        self.acc_path = d / "stream_accounts.json"
        try:
            self.accounts = json.loads(self.acc_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.accounts = {}
        self.prices, self.sol_usd, self.sol_ts = {}, None, 0.0
        self.subs = {}  # konto -> {"mint", "role", "sub"}
        self.pending = {}  # id zapytania -> konto
        self.by_sub = {}  # id subskrypcji -> konto
        self.vault = {}  # mint -> {"base": ilosc, "quote": ilosc}
        self.req_id, self.ws, self.dirty = 0, None, False
        self.tick_files, self.last_watch, self.last_write = {}, 0.0, 0.0
        self.stats = {"ticks": 0, "reconnects": 0, "started": int(time.time()), "migrations": 0}
        self.mig_req, self.mig_sub, self.mig_seen, self.migrations = None, None, set(), []

    # --- HTTP
    def http_json(self, url, body=None):
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                         headers={"content-type": "application/json", "accept": "application/json", "User-Agent": "research-client"})
            return json.load(urllib.request.urlopen(req, timeout=20))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            return None

    def rpc(self, method, params):
        j = self.http(self.a.rpc_http, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        return (j or {}).get("result")

    def account_data(self, addr):
        r = self.rpc("getAccountInfo", [addr, {"encoding": "base64"}])
        v = (r or {}).get("value")
        return (v["owner"], base64.b64decode(v["data"][0])) if v else (None, None)

    # --- adresy
    def resolve(self, mint, info):
        """mint -> {"src": "curve", "curve": adres} albo {"src": "pool", "base_vault", "quote_vault"} (zapamietane)."""
        known = self.accounts.get(mint)
        if known and known.get("src") in ("pool", "damm"):
            return known
        curve = info.get("bonding_curve") or (known or {}).get("curve") or bonding_curve_address(mint)
        complete = info.get("complete")
        if complete is None:
            owner, data = self.account_data(curve)
            dec = decode_curve(data) if owner == PUMP_PROGRAM and data else None
            complete = dec[2] if dec else True
        if not complete:
            r = {"src": "curve", "curve": curve, "dec": info.get("dec") or 6}
        else:
            pool = info.get("pool") or self.find_pool(mint)
            owner, data = self.account_data(pool) if pool else (None, None)
            if owner == DAMM_PROGRAM and data:  # Meteora DAMM v2: cena z konta puli, plynnosc = SOL w skarbcu puli
                dm = decode_damm(data)
                if not dm or dm["token_a_mint"] != mint or dm["token_b_mint"] != WSOL:
                    return None
                r = {"src": "damm", "pool": pool, "quote_vault": dm["b_vault"], "dec": info.get("dec") or 6}
            else:
                p = decode_pool(data) if owner == PUMPSWAP_PROGRAM and data else None
                if not p or p["base_mint"] != mint or p["quote_mint"] != WSOL:
                    return None
                r = {"src": "pool", "pool": pool, "base_vault": p["base_vault"], "quote_vault": p["quote_vault"], "dec": info.get("dec") or 6}
        self.accounts[mint] = r
        self.acc_path.write_text(json.dumps(self.accounts), encoding="utf-8")
        return r

    def find_pool(self, mint):
        """Pula PumpSwap monety spoza listy Popularne (np. pozycja z radaru) - DexScreener, raz na monete."""
        j = self.http(f"https://api.dexscreener.com/tokens/v1/solana/{mint}")
        pairs = [p for p in (j if isinstance(j, list) else []) if (p.get("quoteToken") or {}).get("address") == WSOL]
        for p in pairs:
            if p.get("dexId") == "pumpswap":
                return p.get("pairAddress")
        for p in pairs:  # Meteora DAMM v2 (sprawdzane po wlascicielu konta w resolve)
            if str(p.get("dexId", "")).startswith("meteora") and "dbc" not in str(p.get("dexId")):
                return p.get("pairAddress")
        return None

    # --- kurs SOL
    def refresh_sol(self):
        if time.time() - self.sol_ts < self.a.sol_every:
            return
        j = self.http(f"https://lite-api.jup.ag/price/v3?ids={WSOL}")
        try:
            self.sol_usd = float(j[WSOL]["usdPrice"])
            self.sol_ts = time.time()
        except (KeyError, TypeError, ValueError):
            self.sol_ts = time.time() - self.a.sol_every + 10  # ponow za 10 s

    # --- subskrypcje
    def subscribe(self, account, mint, role):
        self.req_id += 1
        self.pending[self.req_id] = account
        self.subs[account] = {"mint": mint, "role": role, "sub": None}
        self.ws.send({"jsonrpc": "2.0", "id": self.req_id, "method": "accountSubscribe",
                      "params": [account, {"encoding": "base64", "commitment": "confirmed"}]})

    def unsubscribe(self, account):
        s = self.subs.pop(account, None)
        if s and s["sub"] is not None and self.ws:
            self.req_id += 1
            self.by_sub.pop(s["sub"], None)
            self.ws.send({"jsonrpc": "2.0", "id": self.req_id, "method": "accountUnsubscribe", "params": [s["sub"]]})

    def sync_watch(self):
        if time.time() - self.last_watch < self.a.watch_every:
            return
        self.last_watch = time.time()
        want = watchlist(self.dir)
        now = time.time()
        fol = getattr(self, "follow", {})
        for m, info in want.items():
            fol.setdefault(m, (now, info))
        fol = {m: v for m, v in fol.items() if now - v[0] < getattr(self.a, "follow_s", 0)}
        self.follow = fol
        for m, (_t, info) in sorted(fol.items(), key=lambda kv: -kv[1][0]):  # do 2 h po pierwszym pojawieniu (przebiegi do badan)
            if m not in want:
                want[m] = {**info, "why": "śledzenie 2 h"}
        if len(want) > self.a.max_coins:
            log(f"{len(want)} monet do sledzenia - biore {self.a.max_coins} (otwarte pozycje najpierw)")
            rank = {"otwarta pozycja": 0, "śledzenie 2 h": 2}
            want = dict(sorted(want.items(), key=lambda kv: (rank.get(kv[1].get("why"), 1), -fol.get(kv[0], (0,))[0]))[:self.a.max_coins])
        need = {}
        for mint, info in want.items():
            r = self.resolve(mint, info)
            if not r:
                continue
            if r["src"] == "curve":
                need[r["curve"]] = (mint, "curve")
            elif r["src"] == "damm":
                need[r["pool"]] = (mint, "damm")
                need[r["quote_vault"]] = (mint, "dquote")
            else:
                need[r["base_vault"]] = (mint, "base")
                need[r["quote_vault"]] = (mint, "quote")
            self.prices.setdefault(mint, {})["symbol"] = info.get("symbol")
        for acc in [a for a in self.subs if a not in need]:
            self.unsubscribe(acc)
        for acc, (mint, role) in need.items():
            if acc not in self.subs:
                self.subscribe(acc, mint, role)
        gone = {m for m in self.prices if m not in want}
        for m in gone:
            self.prices.pop(m, None)
            self.vault.pop(m, None)
            f = self.tick_files.pop(m, None)
            if f:
                f[1].close()

    # --- aktualizacje
    def on_message(self, text):
        j = json.loads(text)
        if j.get("id") is not None and j.get("id") == self.mig_req:
            self.mig_sub = j.get("result")
            if "error" in j:
                log(f"subskrypcja migracji odrzucona: {j['error']}")
            return
        if j.get("method") == "programNotification":
            p = j.get("params") or {}
            if p.get("subscription") == self.mig_sub:
                self.on_migration(((p.get("result") or {}).get("value") or {}).get("pubkey"))
            return
        if "id" in j:
            acc = self.pending.pop(j["id"], None)
            if acc and acc in self.subs and "result" in j:
                self.subs[acc]["sub"] = j["result"]
                self.by_sub[j["result"]] = acc
            elif acc and "error" in j:
                log(f"subskrypcja {acc[:8]} odrzucona: {j['error']}")
            return
        p = j.get("params") or {}
        acc = self.by_sub.get(p.get("subscription"))
        if not acc or acc not in self.subs:
            return
        v = (p.get("result") or {}).get("value") or {}
        data = base64.b64decode((v.get("data") or [""])[0])
        mint, role = self.subs[acc]["mint"], self.subs[acc]["role"]
        dec = (self.accounts.get(mint) or {}).get("dec", 6)
        if role == "curve":
            c = decode_curve(data)
            if not c:
                return
            if c[2]:  # krzywa zakonczona -> moneta przechodzi na PumpSwap; adresy od nowa przy nastepnej synchronizacji
                self.accounts.pop(mint, None)
                self.unsubscribe(acc)
                self.last_watch = 0
                return
            self.tick(mint, curve_price_sol(c[0], c[1], dec), c[1] / 1e9, "curve")
        elif role in ("damm", "dquote"):
            vv = self.vault.setdefault(mint, {})
            if role == "damm":
                dm = decode_damm(data)
                if not dm:
                    return
                vv["sqrt"] = dm["sqrt_price"]
            else:
                amt = token_amount(data)
                if amt is None:
                    return
                vv["quote"] = amt
            if vv.get("sqrt") and vv.get("quote") is not None:
                self.tick(mint, damm_price_sol(vv["sqrt"], dec), vv["quote"] / 1e9, "damm")
        else:
            amt = token_amount(data)
            if amt is None:
                return
            vv = self.vault.setdefault(mint, {})
            vv[role] = amt
            if vv.get("base") and vv.get("quote"):
                self.tick(mint, (vv["quote"] / 1e9) / (vv["base"] / 10 ** dec), vv["quote"] / 1e9, "pool")

    # --- migracje pump.fun na zywo
    def subscribe_migrations(self):
        """Krzywe pump.fun z flaga complete=1 (moneta konczy krzywa i przechodzi na PumpSwap) - powiadomienie w ~1 blok,
        zamiast czekac na liste 'graduated' (odczyt co 15 s)."""
        if not self.a.migrations:
            return
        self.req_id += 1
        self.mig_req, self.mig_sub = self.req_id, None
        self.ws.send({"jsonrpc": "2.0", "id": self.req_id, "method": "programSubscribe",
                      "params": [PUMP_PROGRAM, {"encoding": "base64", "commitment": "confirmed",
                                                "filters": [{"dataSize": CURVE_SIZE}, {"memcmp": {"offset": 48, "bytes": "2"}}]}]})

    def curve_mint(self, curve):
        """Mint monety z transakcji zakonczenia krzywej (konto tokenow nalezace do krzywej)."""
        sigs = self.rpc("getSignaturesForAddress", [curve, {"limit": 3, "commitment": "confirmed"}]) or []
        for s in sigs:
            tx = self.rpc("getTransaction", [s["signature"], {"encoding": "json", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}])
            m = (tx or {}).get("meta") or {}
            for b in (m.get("preTokenBalances") or []) + (m.get("postTokenBalances") or []):
                if b.get("owner") == curve and b.get("mint"):
                    return b["mint"]
        return None

    def on_migration(self, curve):
        if not curve or curve in self.mig_seen:
            return
        self.mig_seen.add(curve)
        if len(self.mig_seen) > 5000:
            self.mig_seen = set(list(self.mig_seen)[-2000:])
        mint = self.curve_mint(curve)
        if not mint:
            return
        now = time.time()
        self.migrations = ([{"mint": mint, "curve": curve, "ts": round(now, 3)}] + self.migrations)[:50]
        self.stats["migrations"] += 1
        p = self.dir / "migrations.json"
        p.with_suffix(".tmp").write_text(json.dumps({"updated_at_ms": int(now * 1000), "events": self.migrations}), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)
        log(f"migracja na zywo: {mint}")

    def tick(self, mint, price_sol, liq_sol, src):
        if not price_sol or not self.sol_usd:
            return
        now = time.time()
        usd = price_sol * self.sol_usd
        self.prices.setdefault(mint, {}).update(usd=usd, sol=price_sol, ts=now, liq_sol=round(liq_sol, 3), src=src)
        self.stats["ticks"] += 1
        self.dirty = True
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        f = self.tick_files.get(mint)
        if not f or f[0] != day:
            if f:
                f[1].close()
            p = self.dir / "ticks" / day / f"{mint}.csv"
            p.parent.mkdir(parents=True, exist_ok=True)
            new = not p.exists()
            fh = p.open("a", encoding="utf-8")
            if new:
                fh.write("ts_ms,price_usd,price_sol,liq_sol,src\n")
            f = self.tick_files[mint] = (day, fh)
        f[1].write(f"{int(now * 1000)},{usd:.10g},{price_sol:.10g},{liq_sol:.4f},{src}\n")

    def write(self):
        now = time.time()
        if now - self.last_write < 1.0:
            return
        self.last_write = now
        for _, fh in self.tick_files.values():
            fh.flush()
        out = {"updated_at_ms": int(now * 1000), "sol_usd": self.sol_usd, "connected": self.ws is not None,
               "rpc": urllib.parse.urlsplit(self.a.rpc_ws).hostname, "subscriptions": len(self.subs), **self.stats,
               "prices": {m: p for m, p in self.prices.items() if p.get("usd")}}
        p = self.dir / "stream_prices.json"
        p.with_suffix(".tmp").write_text(json.dumps(out), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)
        self.dirty = False

    def prune(self):
        root = self.dir / "ticks"
        if not root.exists():
            return
        cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - self.a.keep_days * 86400))
        for day in root.iterdir():
            if day.is_dir() and day.name < cutoff:
                shutil.rmtree(day, ignore_errors=True)

    def connect(self):
        self.ws = WS(self.a.rpc_ws)
        self.subs, self.pending, self.by_sub, self.vault = {}, {}, {}, {}
        self.last_watch = 0
        log(f"polaczono z {urllib.parse.urlsplit(self.a.rpc_ws).hostname}")
        self.subscribe_migrations()

    def run(self):
        backoff, last_prune, since = 1, 0.0, 0.0
        while True:
            try:
                if not self.ws:
                    self.connect()
                    since = time.time()
                self.refresh_sol()
                self.sync_watch()
                end = time.time() + 1.0
                while time.time() < end:
                    msg = self.ws.recv(timeout=max(0.05, end - time.time()))
                    if msg is None:
                        break
                    self.on_message(msg)
                self.write()
                if time.time() - last_prune > 3600:
                    self.prune()
                    last_prune = time.time()
            except (ConnectionError, OSError, ValueError) as e:
                # publiczny wezel zrywa polaczenia co kilkadziesiat sekund - po dluzszym polaczeniu wracamy od razu,
                # przy powtarzajacych sie szybkich bledach czekamy coraz dluzej (do 2 min)
                backoff = 1 if time.time() - since > 15 else min(backoff * 2, 120)
                log(f"strumien przerwany: {type(e).__name__}: {e} - ponowne polaczenie za {backoff} s")
                if self.ws:
                    self.ws.close()
                self.ws = None
                self.stats["reconnects"] += 1
                self.write()
                time.sleep(backoff)


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="paper_trading")
    ap.add_argument("--rpc-ws", default=os.environ.get("SOLANA_WS") or "wss://api.mainnet-beta.solana.com")
    ap.add_argument("--rpc-http", default=os.environ.get("SOLANA_RPC") or "https://api.mainnet-beta.solana.com")
    ap.add_argument("--max-coins", type=int, default=int(os.environ.get("PRICESTREAM_MAX_COINS") or 150),
                    help="najwiecej monet naraz (limit polaczenia i transferu)")
    ap.add_argument("--follow-s", type=float, default=7200.0, help="monety z list obserwowanych sledzimy jeszcze tyle s po pierwszym pojawieniu")
    ap.add_argument("--watch-every", type=float, default=15.0, help="co ile s odswiezamy liste obserwowanych")
    ap.add_argument("--sol-every", type=float, default=60.0, help="co ile s kurs SOL/USD")
    ap.add_argument("--migrations", type=int, default=1, help="1 = wykrywanie migracji pump.fun na zywo (migrations.json)")
    ap.add_argument("--keep-days", type=int, default=14, help="ile dni zapisu ticks/ trzymamy")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log("start strumienia cen (tylko odczyt): mlode monety z listy Popularne i otwarte pozycje botow, Solana")
    PriceStream(d, a).run()


if __name__ == "__main__":
    main()
