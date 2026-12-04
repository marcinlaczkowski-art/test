"""
Wykonanie transakcji na Solanie dla bota livepart: wycena i transakcja z Jupitera (swap SOL <-> token), podpis kluczem
z pliku (format Solana CLI: tablica JSON 64 bajtow), wyslanie i potwierdzenie przez wezel RPC, odczyt faktycznych kwot.

Tryby:
  * NA SUCHO (domyslnie): tylko wycena z Jupitera (ile tokenow / SOL wyszloby naprawde) - nic nie jest podpisywane ani wysylane,
  * NA ZYWO: tylko gdy jednoczesnie --live, zmienna srodowiskowa LIVE_TRADING=YES i istnieje plik klucza.
Klucz nigdy nie trafia do logow, podsumowan ani repozytorium.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request

from tools import net_stats  # noqa: E402
from tools.price_stream import b58decode, b58encode

WSOL = "So11111111111111111111111111111111111111112"
LITE_JUP = "https://lite-api.jup.ag"  # darmowe API Jupitera bez klucza (wspolny limit, wygaszane)
# kontrola wyceny Jupitera przy sprzedazy: wycena > QUOTE_MAX_X x wartosc wg mediany cen ostatnich transakcji jest obcinana
# (zdarzaly sie wyceny 6-300x wyzsze niz realny rynek - fikcyjne zyski w symulacji)
TRADES_URL = (os.environ.get("PF_BASE") or "https://frontend-api-v3.pump.fun") + "/trades/solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp/{}?limit=20"
QUOTE_MAX_X = 2.0
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")


def compact_u16(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_compact_u16(buf, i):
    n = shift = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, i
        shift += 7


def tx_fee_payer(raw):
    """Pierwszy klucz wiadomosci (placacy oplaty = pierwszy podpisujacy) z transakcji (legacy albo v0)."""
    nsig, i = read_compact_u16(raw, 0)
    msg = raw[i + 64 * nsig:]
    j = 1 if msg[0] & 0x80 else 0
    j += 3
    nkeys, j = read_compact_u16(msg, j)
    return b58encode(msg[j:j + 32]) if nkeys else None


def sign_tx(raw, signing_key):
    """Podpisuje transakcje (pierwszy podpis = nasz). raw: bajty transakcji z pustymi podpisami."""
    nsig, i = read_compact_u16(raw, 0)
    msg = raw[i + 64 * nsig:]
    sig = signing_key.sign(msg).signature
    return raw[:i] + sig + raw[i + 64:]


def close_account_tx(owner, token_account, token_program, blockhash):
    """Transakcja legacy (bez podpisu) zamykajaca puste konto tokena - kaucja (~0.002 SOL) wraca do wlasciciela."""
    keys = [b58decode(owner), b58decode(token_account), b58decode(token_program)]
    header = bytes([1, 0, 1])  # 1 podpisujacy (wlasciciel, zapis), 0 tylko-odczyt podpisujacych, 1 tylko-odczyt (program)
    ix = bytes([2]) + compact_u16(3) + bytes([1, 0, 0]) + compact_u16(1) + bytes([9])  # CloseAccount(konto, cel, wlasciciel)
    msg = header + compact_u16(len(keys)) + b"".join(keys) + b58decode(blockhash) + compact_u16(1) + ix
    return compact_u16(1) + bytes(64) + msg


class Executor:
    def __init__(self, a, http=None, signing_key=None, pubkey=None):
        self.a = a
        self.http = http or self.http_json
        self.key, self.pubkey = signing_key, pubkey
        self.live = bool(signing_key and pubkey)
        self.sol_cache = (0.0, None)
        self.dec_cache = {}
        self.px_cache, self.cooldown = {}, 0.0
        self.mk_cache, self.capped = {}, 0
        self.transient = False  # ostatnia nieudana wycena: True = limit zapytan / siec (ponowic), False = brak trasy (brak plynnosci)

    @classmethod
    def from_args(cls, a, env):
        """NA ZYWO tylko przy --live + LIVE_TRADING=YES + pliku klucza; inaczej NA SUCHO (powod w self.why_dry)."""
        why = None
        key = pub = None
        if not a.live:
            why = "brak --live"
        elif env.get("LIVE_TRADING") != "YES":
            why = "zmienna LIVE_TRADING nie jest ustawiona na YES"
        else:
            try:
                from nacl.signing import SigningKey
                raw = bytes(json.loads(open(a.keypair, encoding="utf-8").read()))
                key = SigningKey(raw[:32])
                pub = b58encode(bytes(key.verify_key))
                if len(raw) == 64 and raw[32:] != bytes(key.verify_key):
                    raise ValueError("klucz publiczny w pliku nie pasuje do prywatnego")
            except Exception as e:  # noqa: BLE001
                key = pub = None
                why = f"nie wczytano klucza ({type(e).__name__})"
        ex = cls(a, signing_key=key, pubkey=pub)
        ex.why_dry = why
        return ex

    # --- siec ---
    def http_json(self, url, body=None, timeout=20):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"content-type": "application/json", "accept": "application/json", "User-Agent": "research-client"}
        key = os.environ.get("JUP_API_KEY", "").strip()
        if key and url.startswith(LITE_JUP):  # klucz Jupitera (portal.jup.ag): api.jup.ag z wlasnym limitem zamiast wspolnego lite-api
            url = "https://api.jup.ag" + url[len(LITE_JUP):]
            headers["x-api-key"] = key
        req = urllib.request.Request(url, data=data, headers=headers)
        t0 = time.time()
        try:
            out = json.load(urllib.request.urlopen(req, timeout=timeout))
            net_stats.record(url, time.time() - t0)
            return out
        except urllib.error.HTTPError as e:
            net_stats.record(url, time.time() - t0, ok=False)
            try:
                return {"error": json.load(e)}
            except Exception:  # noqa: BLE001
                return {"error": f"HTTP {e.code}"}
        except Exception as e:  # noqa: BLE001
            net_stats.record(url, time.time() - t0, ok=False)
            return {"error": f"{type(e).__name__}"}

    def rpc(self, method, params):
        """Zapytanie do wezla z krotkim limitem czasu (--rpc-timeout-s) - wolny wezel nie moze zatrzymac bota na minuty."""
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        t = getattr(self.a, "rpc_timeout_s", 6.0)
        j = (self.http(self.a.rpc_url, body, timeout=t) if self.http == self.http_json else self.http(self.a.rpc_url, body)) or {}
        return j.get("result"), j.get("error")

    def status(self, sig, history=True):
        """'ok' (potwierdzona), 'failed', albo None (jeszcze nie wiadomo)."""
        r, _ = self.rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": history}])
        st = ((r or {}).get("value") or [None])[0] if isinstance(r, dict) else None
        if not st:
            return None
        if st.get("err"):
            return "failed"
        return "ok" if st.get("confirmationStatus") in ("confirmed", "finalized") else None

    # --- ceny i dane ---
    def sol_usd(self):
        ts, v = self.sol_cache
        if v and time.time() - ts < 60:
            return v
        j = self.http(f"{self.a.jup_price_url}?ids={WSOL}") or {}
        try:
            v = float(j[WSOL]["usdPrice"])
            self.sol_cache = (time.time(), v)
        except (KeyError, TypeError, ValueError):
            pass
        return self.sol_cache[1]

    def decimals(self, mint):
        if mint not in self.dec_cache:
            r, _ = self.rpc("getTokenSupply", [mint])
            try:
                self.dec_cache[mint] = int(r["value"]["decimals"])
            except (KeyError, TypeError, ValueError):
                return 6
        return self.dec_cache[mint]

    def sol_balance(self):
        if not self.live:
            return None
        r, _ = self.rpc("getBalance", [self.pubkey, {"commitment": "confirmed"}])
        return (r or {}).get("value") if isinstance(r, dict) else None

    def token_accounts(self, mint):
        """[(adres, ilosc, program, lamporty kaucji)] kont tokena portfela dla mint."""
        out = []
        for prog in TOKEN_PROGRAMS:
            r, _ = self.rpc("getTokenAccountsByOwner", [self.pubkey, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
            for acc in (r or {}).get("value") or [] if isinstance(r, dict) else []:
                try:
                    amt = int(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                    out.append((acc["pubkey"], amt, acc["account"]["owner"], int(acc["account"].get("lamports") or 0)))
                except (KeyError, TypeError, ValueError):
                    continue
            if out:
                break
        return out

    def token_balance(self, mint):
        return sum(x[1] for x in self.token_accounts(mint)) if self.live else None

    # --- transakcje ---
    def exec_price(self, mint, amount, dec, ttl):
        """Realna cena tokena (USD): ile SOL dalaby sprzedaz `amount` teraz (wycena Jupitera, z oplatami pul i wplywem na cene).
        Pamiec na `ttl` s na monete. Brak trasy = moneta bez plynnosci -> cena prawie 0. Blad sieci / limit -> None."""
        hit = self.px_cache.get(mint)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        if time.time() < self.cooldown or amount <= 0:
            return hit[1] if hit else None
        q = self.http(f"{self.a.jup_url}/quote?inputMint={mint}&outputMint={WSOL}&amount={int(amount)}"
                      f"&slippageBps={self.a.slippage_bps}&restrictIntermediateTokens=true")
        sol = self.sol_usd()
        if isinstance(q, dict) and "outAmount" in q and sol:
            px = self.sane_out(mint, amount, int(q["outAmount"])) / 1e9 * sol / (amount / 10 ** dec)
        elif isinstance(q, dict) and "ROUTE" in str(q.get("errorCode") or q.get("error") or "").upper():
            px = 1e-15  # nikt nie kupi - tokeny bez wartosci
        else:
            if "429" in str((q or {}).get("error")):
                self.cooldown = time.time() + 10
            return hit[1] if hit else None
        self.px_cache[mint] = (time.time(), px)
        if len(self.px_cache) > 500:
            self.px_cache = {k: v for k, v in self.px_cache.items() if time.time() - v[0] < 600}
        return px

    def market_lamports(self, mint, amount):
        """Wartosc `amount` (najmniejsze jednostki) wg mediany cen 20 ostatnich transakcji (lamporty) albo None. Pamiec 15 s."""
        hit = self.mk_cache.get(mint)
        if not hit or time.time() - hit[0] > 15:
            j = self.http(TRADES_URL.format(mint))
            px = []
            for t in ((j or {}).get("trades") or [] if isinstance(j, dict) else []):
                try:
                    raw, v = int(t["baseAmount"]["raw"]), float(t.get("valueNative") or 0)
                except (KeyError, TypeError, ValueError):
                    continue
                if raw > 0 and v > 0:
                    px.append(v * 1e9 / raw)
            px.sort()
            hit = (time.time(), px[len(px) // 2] if len(px) >= 3 else None)
            self.mk_cache[mint] = hit
            if len(self.mk_cache) > 500:
                self.mk_cache = {k: v for k, v in self.mk_cache.items() if time.time() - v[0] < 60}
        return None if hit[1] is None else int(hit[1] * amount)

    def sane_out(self, mint, amount, out):
        """Wycena sprzedazy obcieta do wartosci wg transakcji, gdy jest ponad QUOTE_MAX_X razy wyzsza (fikcyjna trasa/pula)."""
        mk = self.market_lamports(mint, amount)
        if mk is not None and out > QUOTE_MAX_X * mk:
            self.capped += 1
            return mk
        return out

    def quote(self, in_mint, out_mint, amount):
        if amount <= 0:
            return None
        q = self.http(f"{self.a.jup_url}/quote?inputMint={in_mint}&outputMint={out_mint}&amount={int(amount)}"
                      f"&slippageBps={self.a.slippage_bps}&restrictIntermediateTokens=true")
        if not isinstance(q, dict) or "outAmount" not in q or q.get("inputMint") != in_mint or q.get("outputMint") != out_mint \
                or int(q.get("inAmount", -1)) != int(amount):
            err = str(q.get("errorCode") or q.get("error") or "") if isinstance(q, dict) else ""
            self.transient = not any(w in err.upper() for w in ("ROUTE", "NOT_TRADABLE", "NOT TRADABLE"))
            return None
        self.transient = False
        if out_mint == WSOL and not self.live:  # symulacja sprzedazy: bez fikcyjnych wycen (na zywo liczy sie faktyczna transakcja)
            out = self.sane_out(in_mint, amount, int(q["outAmount"]))
            if out != int(q["outAmount"]):
                q = {**q, "outAmount": str(out), "capped": True}
        return q

    def swap(self, in_mint, out_mint, amount, max_impact=None, check=None):
        """Zamiana amount (najmniejsze jednostki) in_mint -> out_mint. max_impact: odrzuc wycene z wiekszym wplywem na cene;
        check(quote) -> opis bledu albo None: dodatkowy warunek sprawdzany PRZED podpisem (np. cena kupna wobec ceny bota).
        Zwraca dict: ok, dry, in_amount, out_amount (faktyczne lub z wyceny), sol_fee (lamporty, tylko na zywo), sig, error."""
        q = self.quote(in_mint, out_mint, amount)
        if not q:
            return {"ok": False, "error": "brak wyceny Jupitera (brak trasy albo plynnosci)"}
        base = {"in_amount": int(q["inAmount"]), "quote_out": int(q["outAmount"]), "impact": float(q.get("priceImpactPct") or 0),
                "route": "+".join(r["swapInfo"].get("label", "?") for r in q.get("routePlan") or [])}
        if max_impact is not None and base["impact"] > max_impact:
            return {"ok": False, "error": f"za duży wpływ na cenę ({base['impact']:.1%}, trasa {base['route']})", **base}
        err = check(q) if check else None
        if err:
            return {"ok": False, "error": err, **base}
        if not self.live:
            return {"ok": True, "dry": True, "out_amount": base["quote_out"], **base}
        tip = getattr(self.a, "jito_tip_lamports", 0)
        fee = {"jitoTipLamports": int(tip)} if tip > 0 else             {"priorityLevelWithMaxLamports": {"maxLamports": self.a.max_priority_lamports, "priorityLevel": "high"}}
        body = {"quoteResponse": q, "userPublicKey": self.pubkey, "wrapAndUnwrapSol": True, "dynamicComputeUnitLimit": True,
                "prioritizationFeeLamports": fee}
        s = self.http(f"{self.a.jup_url}/swap", body)
        if not isinstance(s, dict) or not s.get("swapTransaction"):
            return {"ok": False, "error": f"Jupiter nie zbudowal transakcji: {str((s or {}).get('error'))[:120]}", **base}
        raw = base64.b64decode(s["swapTransaction"])
        if tx_fee_payer(raw) != self.pubkey:  # transakcja ma byc placona i podpisana tylko przez nasz portfel
            return {"ok": False, "error": "transakcja z Jupitera ma innego placacego - odrzucona", **base}
        res = self.send(sign_tx(raw, self.key))
        if not res["ok"]:
            return {**base, **res}
        d = self.deltas(res["sig"], in_mint, out_mint)
        if not d:
            return {"ok": True, "sig": res["sig"], "out_amount": base["quote_out"], "note": "brak szczegolow transakcji - kwota z wyceny", **base}
        return {"ok": True, "sig": res["sig"], **base, **d}

    def send(self, signed):
        b64 = base64.b64encode(signed).decode()
        jito = getattr(self.a, "jito_url", "")
        if jito and getattr(self.a, "jito_tip_lamports", 0) > 0:  # z napiwkiem Jito: rownolegle do silnika blokow Jito (szybsze wejscie)
            self.http_json(jito, {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction", "params": [b64, {"encoding": "base64"}]}, timeout=3)
        sig, err = self.rpc("sendTransaction", [b64, {"encoding": "base64", "maxRetries": 3, "preflightCommitment": "confirmed"}])
        if err or not sig:
            return {"ok": False, "error": f"wezel odrzucil transakcje: {str((err or {}).get('message', err))[:160]}"}
        end = time.time() + self.a.confirm_timeout_s
        while time.time() < end:
            st = self.status(sig, history=False)
            if st == "failed":
                return {"ok": False, "sig": sig, "error": "transakcja nieudana (odrzucona przez sieć)"}
            if st == "ok":
                return {"ok": True, "sig": sig}
            time.sleep(0.4)
        # nie wiadomo, czy weszla - bot sprawdza ja pozniej w tle (LiveBot.reconcile), zamiast czekac i stac
        return {"ok": False, "sig": sig, "error": "brak potwierdzenia w czasie - sprawdzam w tle", "unknown": True}

    def deltas(self, sig, in_mint, out_mint):
        """Faktyczne zmiany sald portfela z transakcji: SOL (lamporty, z oplatami) i tokena."""
        tx = None
        for _ in range(4):
            tx, _ = self.rpc("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}])
            if tx:
                break
            time.sleep(0.7)
        if not tx:
            return None
        try:
            keys = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
            i = keys.index(self.pubkey)
            m = tx["meta"]
            sol = m["postBalances"][i] - m["preBalances"][i]

            def tok(rows, mint):
                return sum(int(r["uiTokenAmount"]["amount"]) for r in rows or [] if r.get("owner") == self.pubkey and r.get("mint") == mint)
            mint = out_mint if in_mint == WSOL else in_mint
            t = tok(m.get("postTokenBalances"), mint) - tok(m.get("preTokenBalances"), mint)
        except (KeyError, TypeError, ValueError):
            return None
        if in_mint == WSOL:  # kupno: wydany SOL (z oplatami i kaucja konta), otrzymane tokeny
            return {"sol_spent": -sol, "out_amount": t, "fee": m.get("fee")}
        return {"sol_received": sol, "out_amount": sol, "tokens_sold": -t, "fee": m.get("fee")}

    def close_empty(self, mint):
        """Zamyka puste konta tokena; zwraca odzyskana kaucje (lamporty). Tylko na zywo; bledy nie przerywaja pracy bota."""
        if not self.live:
            return 0
        n = 0
        for acc, amt, prog, lam in self.token_accounts(mint):
            if amt or prog not in TOKEN_PROGRAMS:
                continue
            r, _ = self.rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
            bh = ((r or {}).get("value") or {}).get("blockhash") if isinstance(r, dict) else None
            if not bh:
                continue
            if self.send(sign_tx(close_account_tx(self.pubkey, acc, prog, bh), self.key))["ok"]:
                n += lam
        return n
