"""
Bot KRZYWA (symulacja realna, bez kluczy i bez transakcji) - wejscie na krzywej pump.fun blisko migracji.

Podstawa: analiza 532 startow pump.fun (3.12): kupno, gdy w krzywej jest juz >= 45-60 SOL, z wyjsciem +50% / -30% / 30 min dalo
srednio +8..+12% na 22 monetach (mediana ~0%, przedzial ufnosci -6%..+31% - nieistotne). Ten bot zbiera wieksza probe.

Monety: tylko krzywa pump.fun (jeszcze bez migracji), mlodsze niz --max-coin-age-min: wszystkie nowe starty z uslugi forensics
(forensics_summary.json, co --slow-every s) + listy pump.fun 'graduating' i 'movers' (co --board-every s). Odczyt kont krzywych z wezla
Solany (getMultipleAccounts po 100): monety z >= --fast-from SOL, z list i trzymane co --interval s, pozostale co --slow-every s.
SOL w krzywej = real_sol_reserves, cena z rezerw wirtualnych.
Wejscie: pierwsze PRZEJSCIE progu X SOL widziane przez bota, najwyzej X + --max-overshoot SOL (moneta zobaczona juz powyzej progu
albo przeskok za duzy - bez wejscia; liczone w 'counts').
Wykonanie (symulacja): po --latency-s s ponowny odczyt krzywej; kupno/sprzedaz liczone wzorem krzywej (stala iloczynu na rezerwach
wirtualnych) z oplata --curve-fee-bps za strone + oplata transakcji; po migracji sprzedaz wg wyceny Jupitera (PumpSwap).
Jesli moneta zmigrowala w czasie opoznienia kupna - kupno anulowane.

Warianty (prog X SOL + wyjscie):
  P - +50% albo -30% albo 30 min;  T - ruchomy cel od +20% (sprzedaz przy -25% od szczytu), -30%, 30 min;
  M - trzymanie przez migracje: sprzedaz 120 s po migracji, -30%, 30 min;
  B - sprzedaz w ciemno 30 s po kupnie (bez celu i bez stop-lossa);
  H - polowa przy +50% (wczesniej -30% = calosc), reszta z ruchomym celem -30% od szczytu ceny, najpozniej po 2 h.

  python tools/curve_bot.py --dir paper_trading
"""
import argparse
import base64
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, log, stats  # noqa: E402
from tools.live_bot import CachedGet  # noqa: E402
from tools.live_exec import WSOL, Executor  # noqa: E402
from tools.price_stream import bonding_curve_address  # noqa: E402
from tools.grad_bot import CURVE_VENUES  # noqa: E402

LAMPORTS = 10 ** 9
DEC = 6
SOL_CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
EXITS = {"P": "+50% albo −30% albo 30 min", "T": "ruchomy cel od +20% (−25% od szczytu), −30%, 30 min",
         "M": "trzymanie przez migrację: sprzedaż 120 s po migracji, −30%, 30 min",
         "B": "sprzedaż w ciemno po 30 s (bez celu i stop-lossa)",
         "H": "połowa przy +50% (wcześniej −30% = całość), reszta: ruchomy cel −30% od szczytu, najpóźniej 2 h",
         "Z": "sprzedaż po migracji (spalenie LP) przy pierwszym zysku; −30%; bez migracji 30 min; po migracji najpóźniej 30 min",
         "L": "trzymanie bez stop-lossa i bez limitu czasu do wycofania płynności (krzywa opróżniona albo pula poniżej progu)",
         "N": "po migracji sprzedaż przy pierwszym zysku, bez stop-lossa; po migracji najpóźniej 30 min; bez migracji 60 min; "
              "wcześniej, gdy płynność wycofana",
         "S": "po migracji przy pierwszym zysku sprzedaż 50% (zabezpieczenie), reszta: ruchomy cel −30% od szczytu, najpóźniej 2 h "
              "po migracji; bez stop-lossa; bez zysku 30 min po migracji albo bez migracji 60 min = całość; wcześniej, gdy płynność wycofana"}
DEX = "https://api.dexscreener.com/latest/dex/tokens/"  # plynnosc pul (bez klucza)
DEAD_LIQ = 100.0  # pula ponizej tylu USD - pozycji nie da sie sprzedac (wynik -100%)
CURVE_EMPTY_SOL = 5.0  # krzywa z mniej niz tyle SOL (rownowartosc) - plynnosc wycofana
LIQ_EXITS = ("L", "N", "S")  # warianty z wyjsciem na wycofaniu plynnosci
NO_MIG_MAX = 3600  # warianty bez stop-lossa: bez migracji najpozniej tyle s
STRATS = {"K30": (30, "P"), "K45": (45, "P"), "K60": (60, "P"), "K70": (70, "P"),
          "K45T": (45, "T"), "K60T": (60, "T"), "K45M": (45, "M"), "K60M": (60, "M"),
          "K30B": (30, "B"), "K45B": (45, "B"), "K60B": (60, "B"), "K70B": (70, "B"),
          "K45H": (45, "H"), "K60H": (60, "H"), "K70H": (70, "H")}
TP, SL, MAX_HOLD, ARM, TRAIL, AFTER_MIG, BLIND_S = 0.5, -0.3, 1800, 0.2, 0.25, 120, 30
HALF_TP, HALF_TRAIL, HALF_MAX_HOLD = 0.5, 0.3, 7200


def max_hold(e):
    return HALF_MAX_HOLD if e in ("H", "S") else MAX_HOLD
# monety, ktorych "krzywa" nie byla prawdziwa (np. token $PUMP 3.12: handel na PumpSwap od rana, a odczyt konta krzywej dawal
# 62 SOL i cene 29x nizsza od rynkowej -> fikcyjny wynik +2830%); pozycje usuwane z wynikow przy starcie
VOID_MINTS = {"pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn": "moneta nie była na krzywej (token $PUMP, handel na PumpSwap) — fikcyjna cena wejścia"}
# pojedyncze pozycje z fikcyjna wycena wyjscia (strategia, mint) - poza wynikami
VOID_POS = {("K45M", "6mC42H42ibkiQr6XKn6DzSR9fjyVZod2XmiAT4Hmpump"):
            "fikcyjna wycena Jupitera przy sprzedaży (25 SOL za tokeny warte ok. 0,05 SOL wg transakcji na PumpSwap)"}
QUOTE_CHECK = 1.0  # wycena dajaca > +100% sprawdzana z cenami ostatnich transakcji
QUOTE_MAX_X = 2.0  # wycena wyzsza niz 2x wartosc wg transakcji - obcinana do wartosci wg transakcji
MIN_PROGRESS = 5000  # z list pump.fun bierzemy monety od tylu bps postepu
INIT_REAL_TOKENS = 793_100_000 * 10 ** 6  # tokeny do sprzedania na krzywej pump.fun (postep 100% = migracja)
MAX_REAL_SOL = 100  # wiecej SOL niz w zwyklej krzywej pump.fun (ok. 85 przy migracji) - inny typ krzywej, pomijamy


CURVE_K = 30 * LAMPORTS * 1_073_000_000 * 10 ** 6  # vs * vt zwyklej krzywej pump.fun (30 SOL x 1,073 mld tokenow)


TOKEN_GAP = 279_900_000 * 10 ** 6  # vt - rt krzywej pump.fun (1,073 mld wirtualnych - 793,1 mln do sprzedania) - niezalezne od waluty
SOL_QUOTES = {"11111111111111111111111111111111", WSOL}
USD_QUOTES = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT"}  # 6 miejsc
LAUNCHLAB = "raydium_launchpad"  # Raydium LaunchLab (bonk, stonkfun, raydium) - postep z listy pump.fun, ceny z Jupitera


def pump_curve(cv, tol=0.001):
    """Krzywa programu pump.fun z dowolna waluta (SOL, USDC, wBTC, inna moneta): vt - rt stale jak w pump.fun."""
    return bool(cv) and cv.get("rt") is not None and abs((cv["vt"] - cv["rt"]) / TOKEN_GAP - 1) <= tol


def quote_label(q):
    return "SOL" if not q or q in SOL_QUOTES else USD_QUOTES.get(q) or (q[:4] + "…")


def standard_curve(cv, tol=0.05):
    """Zwykla krzywa pump.fun (stala k jak przy starcie). Inne typy krzyw (np. monety z koncowka adresu ETCH: 0 SOL w krzywej
    przy "98% postepu") daja falszywa cene wejscia - 4.12 dwie takie transakcje pokazaly +3 900 $ ze stawki 5 $."""
    return bool(cv) and abs(cv["vs"] * cv["vt"] / CURVE_K - 1) <= tol


def decode_curve_full(data):
    """Konto krzywej pump.fun -> dict(vt, vs, real_sol, complete) albo None."""
    if not data or len(data) < 49:
        return None
    vt, vs, rt, rs = (int.from_bytes(data[o:o + 8], "little") for o in (8, 16, 24, 32))
    return {"vt": vt, "vs": vs, "rt": rt, "rs": rs, "real_sol": rs / LAMPORTS, "complete": bool(data[48]),
            "progress": max(0.0, min(1.0, 1 - rt / INIT_REAL_TOKENS))}


def progress_strats(pct, exits="PTMBH"):
    """Warianty bota KRZYWA 98%/99%: wejscie przy postepie krzywej >= pct% (te same wyjscia co K.., Z - zysk po migracji)."""
    x = int(pct) if float(pct).is_integer() else pct
    return {f"Q{x}{e if e != 'P' else ''}": (pct, e) for e in exits}


def curve_buy(cv, lam, fee_bps):
    """Ile tokenow (najmniejsze jednostki) za lam lamportow (oplata od wejscia)."""
    net = lam * (1 - fee_bps / 1e4)
    return int(cv["vt"] - cv["vt"] * cv["vs"] / (cv["vs"] + net))


def curve_sell(cv, tokens, fee_bps):
    """Ile lamportow za tokeny (oplata od wyjscia)."""
    out = cv["vs"] - cv["vt"] * cv["vs"] / (cv["vt"] + tokens)
    return int(out * (1 - fee_bps / 1e4))


class CurveBot:
    NAME = "curvesim"

    def __init__(self, d, a, get=None, executor=None, clock=time.time, rpc=None):
        self.dir, self.a, self.clock = d, a, clock
        self.NAME = getattr(a, "name", None) or self.NAME
        self.pct = getattr(a, "progress_entry", 0) or 0  # >0: prog w % postepu krzywej zamiast SOL (bot curve98)
        self.strats = progress_strats(self.pct, getattr(a, "exits", None) or "PTMBH") if self.pct else STRATS
        self.unit = "%" if self.pct else " SOL"
        self.get = get or CachedGet()
        self.ex = executor or Executor.from_args(a, {})
        self.rpc = rpc or self.ex.rpc
        self.state_path = d / f"{self.NAME}_state.json"
        self.st = {"started": int(clock()), "strategies": {}}
        try:
            self.st.update(json.loads(self.state_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        self.init_strats()
        self.coins, self.queue, self.next_board, self.next_starts = {}, [], 0.0, 0.0
        self.src = {"board": 0, "rpc": 0, "quote": 0}
        self.cnt = {"crossings": 0, "seen_above": 0, "overshoot": 0, "cancelled_migrated": 0, "starts_tracked": 0}
        self.curve_addr = {}
        self.dropped = {}  # mint -> czas usuniecia (martwe/stare - nie dodajemy ponownie z listy startow)
        self.all_quotes = getattr(a, "all_quotes", False)  # krzywe pump.fun w innej walucie niz SOL (USDC, wBTC, inne monety)
        self.launchlab = getattr(a, "launchlab", False)  # monety Raydium LaunchLab z list pump.fun
        self.qrate_est = {}  # waluta krzywej -> ostatnie oszacowania kursu (lamporty SOL za najmniejsza jednostke waluty)

    def init_strats(self):
        for k in self.strats:
            s = self.st["strategies"].setdefault(k, {})
            for f, v in (("open", []), ("closed", []), ("void", [])):
                s.setdefault(f, v)
            s["key"] = k
            for f in ("open", "closed"):  # pozycje z fikcyjnymi cenami - poza wynikami (zapis w 'void')
                why = lambda p: VOID_MINTS.get(p["mint"]) or VOID_POS.get((k, p["mint"]))  # noqa: E731
                bad = [p for p in s[f] if why(p)]
                if bad:
                    s[f] = [p for p in s[f] if not why(p)]
                    s["void"] += [{"mint": p["mint"], "entry_ts": p["entry_ts"], "why": why(p),
                                   "pnl_usd": (p.get("live") or {}).get("pnl_usd")} for p in bad]

    def off_curve(self, mint):
        """Moneta juz handlowana poza krzywa (PumpSwap, Meteora, Raydium) - odczyt krzywej nie jest jej cena rynkowa."""
        if mint in VOID_MINTS:
            return True
        j = self.get(f"{PF}/trades/{SOL_CHAIN}/{mint}?limit=50")
        venues = {t.get("venue") for t in ((j or {}).get("trades") or [] if isinstance(j, dict) else [])}
        return bool(venues - set(CURVE_VENUES) - {None})

    def sol_usd(self):
        return self.ex.sol_usd() or 72.0

    def market_lamports(self, mint, tok, dec=DEC):
        """Wartosc tokenow wg mediany cen ostatnich transakcji (lamporty) albo None - kontrola wyceny Jupitera."""
        j = self.get(f"{PF}/trades/{SOL_CHAIN}/{mint}?limit=20")
        px = []
        for t in ((j or {}).get("trades") or [] if isinstance(j, dict) else []):
            try:
                n = int(t["baseAmount"]["raw"]) / 10 ** t["baseAmount"]["decimals"]
                v = float(t.get("valueNative") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if n > 0 and v > 0:
                px.append(v / n)
        if len(px) < 3:
            return None
        px.sort()
        return int(px[len(px) // 2] * tok / 10 ** dec * LAMPORTS)

    def checked(self, p, out):
        """Wycena Jupitera obcieta, gdy jest niewiarygodnie wysoka wzgledem cen transakcji (np. 335x przy realnym spadku)."""
        if out is None or out <= p["live"]["sol_in"] * (1 + QUOTE_CHECK):
            return out
        mk = self.market_lamports(p["mint"], p["live"]["tokens_left"], p["live"].get("dec", DEC))
        if mk is not None and out > QUOTE_MAX_X * mk:
            self.cnt["quote_capped"] = self.cnt.get("quote_capped", 0) + 1
            return mk
        return out

    # --- dane
    def coin(self, m, created, now):
        if m not in self.coins:
            self.coins[m] = {"mint": m, "symbol": None, "created": created, "first_seen": now, "last_real": None, "crossed": set(),
                             "seen_above": set(), "curve": None, "complete_ts": None, "board_ts": 0, "next_read": 0.0}
        return self.coins[m]

    def starts(self, now):
        """Wszystkie nowe starty pump.fun z uslugi forensics (adres krzywej + ocena startu)."""
        if now < self.next_starts:
            return
        self.next_starts = now + self.a.slow_every
        try:
            j = json.loads((self.dir / "forensics_summary.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for x in j.get("launches") or []:
            m, ts = x.get("mint"), x.get("ts") or 0
            if not m or now - ts > self.a.max_coin_age_min * 60 or m in self.dropped:
                continue
            new = m not in self.coins
            c = self.coin(m, ts, now)
            if new:
                self.cnt["starts_tracked"] += 1
                c.update(score=x.get("score"), dev_pct=x.get("dev_pct"), bundle_pct=x.get("bundle_pct"))
            if x.get("curve"):
                self.curve_addr.setdefault(m, x["curve"])

    def board(self, now):
        if now < self.next_board:
            return
        self.next_board = now + self.a.board_every
        for b in ("graduating?limit=100", "movers"):
            j = self.get(f"{PF}/coins/boards/{b}")
            self.src["board"] += 1
            for c in (j or {}).get("coins") or [] if isinstance(j, dict) else []:
                prog = c.get("program")
                if not c.get("mint") or not str(c.get("chain_id", "")).startswith("solana"):
                    continue
                if prog == LAUNCHLAB and self.launchlab:
                    self.board_launchlab(c, now)
                    continue
                if prog != "pump" or c.get("complete"):
                    continue
                if (c.get("progress_bps") or 0) < MIN_PROGRESS:
                    continue
                q = c.get("quote_mint")
                if q and q not in SOL_QUOTES and not self.all_quotes:
                    continue
                created = (c.get("created_timestamp") or 0) / 1000
                if not created or now - created > self.a.max_coin_age_min * 60:
                    continue
                c0 = self.coin(c["mint"], created, now)
                c0.update(symbol=(c.get("symbol") or "").strip() or c0["symbol"], holders=c.get("holder_count"), top10=c.get("top10_share_bps"),
                          dev=c.get("dev_share_bps"), sniper=c.get("sniper_share_bps"), bundler=c.get("bundler_share_bps"), mc=c.get("usd_market_cap"),
                          board_ts=now, quote=q or c0.get("quote"), board_px=c.get("price_usd"))

    def board_launchlab(self, c, now):
        """Raydium LaunchLab: poziom = postep z listy pump.fun (co --board-every s), migracja = complete / 100%."""
        created = (c.get("created_timestamp") or 0) / 1000
        if not created or now - created > self.a.max_coin_age_min * 60 or c["mint"] in self.dropped:
            return
        c0 = self.coin(c["mint"], created, now)
        c0.update(kind=LAUNCHLAB, symbol=(c.get("symbol") or "").strip() or c0["symbol"], holders=c.get("holder_count"),
                  top10=c.get("top10_share_bps"), dev=c.get("dev_share_bps"), sniper=c.get("sniper_share_bps"),
                  bundler=c.get("bundler_share_bps"), mc=c.get("usd_market_cap"), board_ts=now, quote=c.get("quote_mint"),
                  platform=c.get("platform") or c.get("launchpad"), dec=c.get("base_decimals") or DEC)
        prog = (c.get("progress_bps") or 0) / 100
        if c.get("complete") or prog >= 100:
            c0["complete_ts"] = c0["complete_ts"] or now
            return
        if self.pct and prog:
            self.cross(c["mint"], c0, prog, None, now)

    # --- kurs waluty krzywej (lamporty SOL za najmniejsza jednostke waluty)
    def qrate(self, q):
        if not q or q in SOL_QUOTES:
            return 1.0
        if q in USD_QUOTES:
            return 1e3 / self.sol_usd()  # 1 jednostka = 1e-6 USD
        est = sorted(self.qrate_est.get(q) or [])
        return est[len(est) // 2] if est else None

    def learn_rate(self, c, cv, now):
        """Kurs innej waluty z ceny USD monety na liscie pump.fun i ceny z rezerw krzywej (odczyt w ciagu 10 s od listy)."""
        q = c.get("quote")
        if not q or q in SOL_QUOTES or q in USD_QUOTES or not c.get("board_px") or now - c.get("board_ts", 0) > 10 or not cv["vs"]:
            return
        try:
            usd_tok_raw = float(c["board_px"]) / 10 ** DEC
        except (TypeError, ValueError):
            return
        r = usd_tok_raw / (cv["vs"] / cv["vt"]) / self.sol_usd() * LAMPORTS
        if r > 0:
            self.qrate_est[q] = ((self.qrate_est.get(q) or []) + [r])[-15:]

    def addr(self, mint):
        if mint not in self.curve_addr:
            self.curve_addr[mint] = bonding_curve_address(mint)
        return self.curve_addr[mint]

    def read_curves(self, mints):
        """mint -> stan krzywej (getMultipleAccounts po 100)."""
        out = {}
        mints = [m for m in mints if (self.coins.get(m) or {}).get("kind") != LAUNCHLAB]
        for i in range(0, len(mints), 100):
            part = mints[i:i + 100]
            r, _ = self.rpc("getMultipleAccounts", [[self.addr(m) for m in part], {"encoding": "base64", "commitment": "confirmed"}])
            self.src["rpc"] += 1
            for m, acc in zip(part, (r or {}).get("value") or [] if isinstance(r, dict) else []):
                if acc and acc.get("data"):
                    cv = decode_curve_full(base64.b64decode(acc["data"][0]))
                    c = self.coins.get(m) or {}
                    if cv and c.get("quote") is None and standard_curve(cv):
                        c["quote"] = WSOL
                    r = self.qrate(c.get("quote")) if cv else None
                    if cv:
                        cv["quote"], cv["rate"] = c.get("quote"), r
                        if r:
                            cv["real_sol"] = cv["rs"] * r / LAMPORTS  # SOL (rownowartosc) w krzywej
                    out[m] = cv
        return out

    def buy_tokens(self, cv, lam):
        return curve_buy(cv, lam / (cv.get("rate") or 1.0), self.a.curve_fee_bps)

    def sell_lamports(self, cv, tok):
        return int(curve_sell(cv, tok, self.a.curve_fee_bps) * (cv.get("rate") or 1.0))

    def level(self, cv):
        """Poziom krzywej porownywany z progiem: % postepu (curve98) albo SOL w krzywej."""
        return cv["progress"] * 100 if self.pct else cv["real_sol"]

    def held(self):
        return {p["mint"] for s in self.st["strategies"].values() for p in s["open"]}

    # --- wejscia
    def scan(self, now):
        held = self.held()
        live = []
        for m, c in self.coins.items():
            if c["complete_ts"] and m not in held or c.get("kind") == LAUNCHLAB:
                continue
            fast = m in held or now - c["board_ts"] < 120 or (c["last_real"] or 0) >= self.a.fast_from
            if fast or now >= c["next_read"]:
                live.append(m)
                c["next_read"] = now + self.a.slow_every
        cur = self.read_curves(live) if live else {}
        for m, cv in cur.items():
            c = self.coins[m]
            if cv:
                self.learn_rate(c, cv, now)
            if not cv or not (standard_curve(cv) or (self.all_quotes and pump_curve(cv) and c.get("quote"))):
                continue
            if cv.get("rate") is None:
                self.cnt["quote_unknown"] = self.cnt.get("quote_unknown", 0) + 1
                continue
            if cv["real_sol"] > MAX_REAL_SOL and (c.get("quote") or WSOL) in SOL_QUOTES:  # inne waluty: wieksze krzywe (np. wBTC ~1,6x)
                continue
            c["curve"], c["curve_ts"] = cv, now
            if cv["complete"] and not c["complete_ts"]:
                c["complete_ts"] = now
            if cv["complete"]:
                continue
            self.cross(m, c, self.level(cv), cv["real_sol"], now)
        # wyrzucamy (gdy nie trzymane): zmigrowane > 15 min temu, za stare, martwe (> 20 min i < 5 SOL w krzywej)
        for m, c in list(self.coins.items()):
            if m in held:
                continue
            age = now - c["created"]
            if (c["complete_ts"] and now - c["complete_ts"] > 900) or age > self.a.max_coin_age_min * 60 \
                    or (age > 1200 and (c["last_real"] or 0) < 5 and now - c["board_ts"] > 120):
                self.coins.pop(m, None)
                self.curve_addr.pop(m, None)
                self.dropped[m] = now
        if len(self.dropped) > 20000:
            self.dropped = {m: t for m, t in self.dropped.items() if now - t < self.a.max_coin_age_min * 60}

    def cross(self, m, c, lvl, real_sol, now):
        """Przejscie progu -> kolejka kupna (po --latency-s)."""
        prev = c.get("last_lvl")
        over = (getattr(self.a, "max_overshoot_pct", 1.5) if self.pct else self.a.max_overshoot)
        for x in sorted({x for x, _e in self.strats.values()}):
            if x in c["crossed"] or x in c["seen_above"] or lvl < x:
                continue
            if prev is None or prev >= x:
                c["seen_above"].add(x)
                self.cnt["seen_above"] += 1
            elif lvl > x + over:
                c["seen_above"].add(x)
                self.cnt["overshoot"] += 1
            else:
                c["crossed"].add(x)
                self.cnt["crossings"] += 1
        for k, (x, _e) in self.strats.items():
            if x in c["crossed"] and not c.get(f"q_{k}"):
                c[f"q_{k}"] = True
                self.queue.append({"due": now + self.a.latency_s, "kind": "buy", "key": k, "mint": m, "decided": now,
                                   "real_sol": real_sol or 0.0, "lvl": lvl})
        c["last_real"], c["last_lvl"] = (real_sol if real_sol is not None else c.get("last_real")), lvl

    def group(self, c):
        if c.get("kind") == LAUNCHLAB:
            return f"LaunchLab ({c.get('platform') or 'raydium'})"
        q = c.get("quote")
        return "pump" if not q or q in SOL_QUOTES else f"pump/{quote_label(q)}"

    def do_buy_launchlab(self, q, c, now):
        """Raydium LaunchLab: kupno wg wyceny Jupitera (WSOL -> moneta)."""
        s = self.st["strategies"][q["key"]]
        if c.get("complete_ts"):
            self.cnt["cancelled_migrated"] += 1
            return
        su = self.sol_usd()
        lam = int(self.a.stake / su * LAMPORTS)
        qt = self.ex.quote(WSOL, c["mint"], lam)
        self.src["quote"] += 1
        tokens = int(qt["outAmount"]) if qt else 0
        if tokens <= 0:
            self.cnt["no_route"] = self.cnt.get("no_route", 0) + 1
            return
        dec = c.get("dec") or DEC
        spent = lam + self.a.fee_lamports
        fill = spent / LAMPORTS * su / (tokens / 10 ** dec)
        x, _e = self.strats[q["key"]]
        age = (now - c["created"]) / 60
        s["open"].append({"mint": c["mint"], "chain": SOL_CHAIN, "symbol": c["symbol"], "entry_ts": int(now), "entry": fill,
                          "stake": spent / LAMPORTS * su, "last": fill, "last_ts": int(now), "max": fill, "min": fill, "unreal": 0.0,
                          "peak_val": 0.0, "why": f"{self.group(c)}: postęp {q['lvl']:.1f}% (próg {x}%, z listy pump.fun), moneta {age:.0f} min"
                          + (f", posiadaczy {c['holders']}" if c.get("holders") else ""),
                          "feat": {"real_sol": None, "progress": round(q["lvl"], 2), "age_min": round(age, 1), "holders": c.get("holders"),
                                   "top10_bps": c.get("top10"), "dev_bps": c.get("dev"), "sniper_bps": c.get("sniper"),
                                   "bundler_bps": c.get("bundler"), "mc": c.get("mc"), "quote": quote_label(c.get("quote"))},
                          "live": {"mode": "NA SUCHO", "group": self.group(c), "sol_usd_entry": su, "sol_in": spent, "tokens": tokens,
                                   "tokens_left": tokens, "dec": dec, "sol_out": 0, "refund": 0, "fill_entry": fill, "pnl_usd": None,
                                   "fills": [{"ts": int(now), "side": "kupno", "sol": spent, "tokens": tokens, "venue": "Jupiter"}]}})

    def do_buy(self, q, now):
        c = self.coins.get(q["mint"])
        if not c:
            return
        if c.get("kind") == LAUNCHLAB:
            return self.do_buy_launchlab(q, c, now)
        cv = self.read_curves([q["mint"]]).get(q["mint"])
        s = self.st["strategies"][q["key"]]
        if not cv or cv["complete"]:
            self.cnt["cancelled_migrated"] += 1
            return
        if not cv.get("rate"):
            return
        if self.off_curve(q["mint"]):
            self.cnt["off_curve"] = self.cnt.get("off_curve", 0) + 1
            self.dropped[q["mint"]] = now
            self.coins.pop(q["mint"], None)
            return
        su = self.sol_usd()
        lam = int(self.a.stake / su * LAMPORTS)
        tokens = self.buy_tokens(cv, lam)
        if tokens <= 0:
            return
        spent = lam + self.a.fee_lamports
        fill = spent / LAMPORTS * su / (tokens / 10 ** DEC)
        x, _e = self.strats[q["key"]]
        age = (now - c["created"]) / 60
        lvl0, lvl1 = q.get("lvl", q["real_sol"]), self.level(cv)
        p = {"mint": c["mint"], "chain": SOL_CHAIN, "symbol": c["symbol"], "entry_ts": int(now), "entry": fill, "stake": spent / LAMPORTS * su,
             "last": fill, "last_ts": int(now), "max": fill, "min": fill, "unreal": 0.0, "peak_val": 0.0,
             "why": (f"krzywa {lvl0:.1f} → {lvl1:.1f}% postępu ({cv['real_sol']:.1f} SOL, próg {x}%)" if self.pct else
                     f"krzywa {q['real_sol']:.1f} → {cv['real_sol']:.1f} SOL (próg {x})") + f", moneta {age:.0f} min"
                    + (f", posiadaczy {c['holders']}" if c.get("holders") else "") + (f", ocena startu {c['score']}" if c.get("score") is not None else ""),
             "feat": {"real_sol": round(cv["real_sol"], 2), "progress": round(cv["progress"] * 100, 2), "real_sol_decided": round(q["real_sol"], 2), "age_min": round(age, 1),
                      "score": c.get("score"), "dev_pct": c.get("dev_pct"), "bundle_pct": c.get("bundle_pct"), "holders": c.get("holders"),
                      "top10_bps": c.get("top10"), "dev_bps": c.get("dev"), "sniper_bps": c.get("sniper"), "bundler_bps": c.get("bundler"),
                      "mc": c.get("mc"), "quote": quote_label(cv.get("quote"))},
             "live": {"mode": "NA SUCHO", "group": self.group(c), "sol_usd_entry": su, "sol_in": spent, "tokens": tokens, "tokens_left": tokens,
                      "dec": DEC, "sol_out": 0, "refund": 0, "fill_entry": fill, "pnl_usd": None,
                      "fills": [{"ts": int(now), "side": "kupno", "sol": spent, "tokens": tokens, "real_sol": round(cv["real_sol"], 2)}]}}
        s["open"].append(p)

    # --- wyjscia
    def value(self, p, now):
        """Ile lamportow dostalibysmy teraz za reszte tokenow (krzywa albo Jupiter po migracji); None = brak danych."""
        c = self.coins.get(p["mint"]) or {}
        cv = c.get("curve")
        tok = p["live"]["tokens_left"]
        if cv and not cv["complete"]:
            return max(0, self.sell_lamports(cv, tok) - self.a.fee_lamports)
        if now - p.get("q_ts", 0) < self.a.quote_every_s and "q_val" in p:
            return p["q_val"]
        qt = self.ex.quote(p["mint"], WSOL, tok)
        self.src["quote"] += 1
        p["q_ts"] = now
        p["q_val"] = None if not qt else self.checked(p, max(0, int(qt["outAmount"]) - self.a.fee_lamports))
        return p["q_val"]

    def pool_liq(self, mint, now):
        """Plynnosc USD najwiekszej puli monety (DexScreener, moneta jako baseToken); None = brak danych. Odczyt co --liq-check-s s."""
        cache = self.__dict__.setdefault("liq_cache", {})
        hit = cache.get(mint)
        if hit and now - hit[0] < getattr(self.a, "liq_check_s", 60):
            return hit[1]
        j = self.get(DEX + mint)
        if not isinstance(j, dict):
            return hit[1] if hit else None
        liq = 0.0
        for x in j.get("pairs") or []:
            if ((x.get("baseToken") or {}).get("address") or "") != mint:
                continue
            try:
                liq = max(liq, float((x.get("liquidity") or {}).get("usd") or 0))
            except (TypeError, ValueError):
                continue
        cache[mint] = (now, liq)
        return liq

    def liq_gone(self, p, c, now):
        """Plynnosc wycofana? -> (powod, martwa) albo None. Na krzywej: < CURVE_EMPTY_SOL SOL; po migracji: pula ponizej --exit-liq-usd
        albo < 10% najwyzszej widzianej (dopiero gdy pula byla juz widoczna - DexScreener pokazuje nowe pule z opoznieniem;
        bez puli przez 30 min po migracji = martwa)."""
        cv = c.get("curve")
        if c.get("complete_ts"):
            p["mig_ts"] = p.get("mig_ts") or c["complete_ts"]
        if cv and not cv["complete"] and not p.get("mig_ts"):  # jeszcze na krzywej
            if cv["real_sol"] < CURVE_EMPTY_SOL:
                return f"płynność wycofana z krzywej ({cv['real_sol']:.1f} SOL)", False
            return None
        if not cv and not p.get("mig_ts") and c.get("kind") != LAUNCHLAB and c:
            return None
        mig = p.get("mig_ts") or p["entry_ts"]  # po restarcie bota (brak stanu krzywej) - liczymy od wejscia
        liq = self.pool_liq(p["mint"], now)
        if liq is None:
            return None
        p["liq"] = round(liq)
        p["liq_max"] = max(p.get("liq_max") or 0, liq)
        lim = getattr(self.a, "exit_liq_usd", 3000.0)
        if p["liq_max"] >= lim and (liq < lim or liq < 0.1 * p["liq_max"]):
            return f"płynność wycofana: pula ${liq:,.0f} (najwyżej ${p['liq_max']:,.0f})", liq < DEAD_LIQ
        if p["liq_max"] < lim and now - mig > 1800:
            return f"brak płynnej puli 30 min po migracji (${liq:,.0f})", liq < DEAD_LIQ
        return None

    def manage(self, now):
        su = self.sol_usd()
        for k, s in self.st["strategies"].items():
            _x, e = self.strats[k]
            for p in list(s["open"]):
                if p.get("closing"):
                    continue
                v = self.value(p, now)
                c = self.coins.get(p["mint"]) or {}
                mig = c.get("complete_ts")
                held_s = now - p["entry_ts"]
                if e == "B" and held_s >= BLIND_S:  # w ciemno: tylko czas, wynik nie ma znaczenia
                    self.sell(s, p, "w ciemno po 30 s", now)
                    continue
                if v is None and e in LIQ_EXITS:
                    gone = self.liq_gone(p, c, now)
                    if gone:
                        p["dead"] = gone[1]
                        self.sell(s, p, gone[0], now)
                    continue
                if v is None:
                    if (mig and now - mig > 600) or held_s > max_hold(e) + 600:  # po migracji brak trasy przez 10 min - nikt nie kupi
                        self.sell(s, p, "brak płynności po migracji", now)
                    continue
                r = (p["live"]["sol_out"] + v) / p["live"]["sol_in"] - 1  # cala pozycja (z czescia juz sprzedana)
                p["unreal"], p["last_ts"] = r, int(now)
                tok = p["live"]["tokens_left"] / 10 ** p["live"].get("dec", DEC)
                if tok:
                    p["last"] = v / LAMPORTS * su / tok
                    p["max"], p["min"] = max(p["max"], p["last"]), min(p["min"], p["last"])
                p["peak_val"] = max(p["peak_val"], r)
                if e == "B":
                    continue  # bez celu i stop-lossa
                if e in LIQ_EXITS:
                    gone = self.liq_gone(p, c, now)
                    if gone:
                        p["dead"] = gone[1]
                        self.sell(s, p, gone[0], now)
                        continue
                if e == "L":  # bez stop-lossa i limitu czasu: tylko wycofanie plynnosci (wyzej)
                    continue
                if e == "N":  # bez stop-lossa: po migracji pierwszy zysk
                    if mig and r > 0:
                        self.sell(s, p, f"zysk po migracji ({r:+.0%})", now)
                    elif mig and now - mig >= MAX_HOLD:
                        self.sell(s, p, "30 min po migracji bez zysku", now)
                    elif not mig and held_s >= NO_MIG_MAX:
                        self.sell(s, p, "brak migracji w 60 min", now)
                    continue
                if e == "S":  # bez stop-lossa: po migracji pierwszy zysk -> polowa, reszta ruchomy cel od szczytu ceny
                    if not p.get("half_done"):
                        if mig and r > 0:
                            p["half_peak"] = p["last"]
                            self.sell(s, p, f"połowa: zysk po migracji ({r:+.0%})", now, frac=0.5)
                        elif mig and now - mig >= MAX_HOLD:
                            self.sell(s, p, "30 min po migracji bez zysku", now)
                        elif not mig and held_s >= NO_MIG_MAX:
                            self.sell(s, p, "brak migracji w 60 min", now)
                    else:
                        p["half_peak"] = max(p.get("half_peak") or p["last"], p["last"])
                        if mig and now - mig >= HALF_MAX_HOLD:
                            self.sell(s, p, f"reszta: limit 2 h po migracji (wynik {r:+.0%})", now)
                        elif p["last"] <= p["half_peak"] * (1 - HALF_TRAIL):
                            self.sell(s, p, f"reszta: ruchomy cel (−30% od szczytu, wynik {r:+.0%})", now)
                    continue
                if e == "Z":  # czekamy na migracje (pula PumpSwap, LP spalone) i sprzedajemy przy pierwszym zysku
                    if r <= SL:
                        self.sell(s, p, "strata −30%", now)
                    elif mig and r > 0:
                        self.sell(s, p, f"zysk po migracji ({r:+.0%})", now)
                    elif mig and now - mig >= MAX_HOLD:
                        self.sell(s, p, "30 min po migracji bez zysku", now)
                    elif not mig and held_s >= MAX_HOLD:
                        self.sell(s, p, "brak migracji w 30 min", now)
                    continue
                if e == "H":
                    if not p.get("half_done"):
                        if r <= SL:
                            self.sell(s, p, "strata −30%", now)
                        elif r >= HALF_TP:
                            p["half_peak"] = p["last"]
                            self.sell(s, p, "połowa przy +50%", now, frac=0.5)
                    else:
                        p["half_peak"] = max(p.get("half_peak") or p["last"], p["last"])
                        if held_s >= HALF_MAX_HOLD:
                            self.sell(s, p, "reszta: limit czasu 2 h", now)
                        elif p["last"] <= p["half_peak"] * (1 - HALF_TRAIL):
                            self.sell(s, p, f"reszta: ruchomy cel (−30% od szczytu, wynik {r:+.0%})", now)
                    continue
                if r <= SL:
                    self.sell(s, p, "strata −30%", now)
                elif held_s >= MAX_HOLD:
                    self.sell(s, p, "limit czasu 30 min", now)
                elif e == "P" and r >= TP:
                    self.sell(s, p, "cel +50%", now)
                elif e == "T" and p["peak_val"] >= ARM and (1 + r) <= (1 + p["peak_val"]) * (1 - TRAIL):
                    self.sell(s, p, f"ruchomy cel (szczyt {p['peak_val']:+.0%})", now)
                elif e == "M" and mig and now - mig >= AFTER_MIG:
                    self.sell(s, p, "120 s po migracji", now)

    def sell(self, s, p, reason, now, frac=None):
        p["closing"] = reason
        self.queue.append({"due": now + self.a.latency_s, "kind": "sell", "key": s["key"], "pos": p, "reason": reason, "tries": 0, "frac": frac})

    def do_sell(self, q, now):
        s, p = self.st["strategies"][q["key"]], q["pos"]
        if p not in s["open"]:
            return
        c = self.coins.get(p["mint"]) or {}
        cur = self.read_curves([p["mint"]]).get(p["mint"])
        if cur:
            c["curve"] = cur
            if cur["complete"] and not c.get("complete_ts"):
                c["complete_ts"] = now
        lv = p["live"]
        frac = q.get("frac")
        tok = lv["tokens_left"] if not frac else min(lv["tokens_left"], int(lv["tokens"] * frac))
        on_curve = bool(cur and not cur["complete"])
        if p.get("dead"):  # pula pusta - nikt nie kupi (wynik -100%)
            on_curve, got = False, 0
        elif on_curve and cur.get("rate"):
            got = max(0, self.sell_lamports(cur, tok) - self.a.fee_lamports)
        else:
            on_curve = False
            qt = self.ex.quote(p["mint"], WSOL, tok)
            self.src["quote"] += 1
            if not qt and (q["tries"] < 20 or (getattr(self.ex, "transient", False) and q["tries"] < 100)):  # brak trasy po migracji / limit - ponawiamy
                q.update(due=now + 3, tries=q["tries"] + 1)
                self.queue.append(q)
                return
            got = self.checked(p, max(0, int(qt["outAmount"]) - self.a.fee_lamports)) if qt else 0
        lv["tokens_left"] -= tok
        lv["sol_out"] += got
        lv["fills"].append({"ts": int(now), "side": "sprzedaż", "sol": got, "tokens": tok, "reason": q["reason"],
                            "venue": "krzywa" if on_curve else ("Jupiter" if c.get("kind") == LAUNCHLAB else "PumpSwap")})
        p.pop("q_val", None)
        if frac and lv["tokens_left"] > 0:  # czesc sprzedana - reszta dalej w pozycji
            p["half_done"], p["closing"] = True, None
            return
        lv["tokens_left"] = 0
        self.close(s, p, q["reason"], now)

    def close(self, s, p, reason, now):
        lv = p["live"]
        su = self.sol_usd()
        lv["pnl_sol"] = lv["sol_out"] - lv["sol_in"]
        lv["pnl_usd"] = round(lv["pnl_sol"] / LAMPORTS * su, 4)
        lv["result"] = round(lv["pnl_sol"] / lv["sol_in"], 4)
        s["open"].remove(p)
        f = lv["fills"][-1]
        exit_px = f["sol"] / LAMPORTS * su / (f["tokens"] / 10 ** lv.get("dec", DEC)) if f["tokens"] else 0
        c = self.coins.get(p["mint"]) or {}
        s["closed"] = ([{**p, "exit_ts": int(now), "exit": exit_px, "result": lv["result"], "reason": reason,
                         "migrated": bool(c.get("complete_ts"))}] + s["closed"])[:1000]

    def run_queue(self, now):
        for q in sorted([q for q in self.queue if q["due"] <= now], key=lambda q: q["due"]):
            self.queue.remove(q)
            (self.do_buy if q["kind"] == "buy" else self.do_sell)(q, now)

    # --- zapis
    def rule_text(self, k):
        x, e = self.strats[k]
        lvl = f"{x:g}% postępu (ok. {85 * x / 100:.0f}+ SOL; po migracji pula PumpSwap, LP spalane zawsze)" if self.pct else f"{x} SOL"
        return (f"wejście: krzywa pump.fun przekracza {lvl} (moneta < {self.a.max_coin_age_min:g} min) • wyjście: {EXITS[e]} • stawka ${self.a.stake:g}, "
                f"opóźnienie {self.a.latency_s:g} s, opłata krzywej {self.a.curve_fee_bps / 100:g}%/stronę + opłata transakcji")

    def summary(self, now):
        su = self.sol_usd()
        strategies, closed_all = [], []
        for k, s in self.st["strategies"].items():
            done = [c["live"]["pnl_usd"] for c in s["closed"]]
            mig = [c for c in s["closed"] if c.get("migrated")]
            opn = [p["unreal"] * p["live"]["sol_in"] / LAMPORTS * su for p in s["open"]]
            wins = sum(x for x in done if x > 0)
            loss = -sum(x for x in done if x < 0)
            by = {"pump": {"pnl_usd": round(sum(done), 2), "closed": len(done), "wins": sum(1 for x in done if x > 0)},
                  "migrowały": {"pnl_usd": round(sum(c["live"]["pnl_usd"] for c in mig), 2), "closed": len(mig),
                                "wins": sum(1 for c in mig if c["live"]["pnl_usd"] > 0)}}
            x, e = self.strats[k]
            strategies.append({"key": k, "name": f"krzywa ≥ {x:g}{self.unit} — {EXITS[e]}", "active": True,
                               "rules": {"text": self.rule_text(k), "take_profit": TP, "stake_usd": self.a.stake, "cost_per_side": 0,
                                         "max_hold_h": BLIND_S / 3600 if e == "B" else max_hold(e) / 3600},
                               "stats": stats(s["closed"], s["open"], self.a.stake), "open": s["open"], "closed": s["closed"][:200],
                               "live_stats": {"pnl_usd": round(sum(done), 2), "closed": len(done), "wins": sum(1 for x in done if x > 0),
                                              "open_pnl_usd": round(sum(opn), 2), "open": len(opn), "equity_usd": round(sum(done) + sum(opn), 2),
                                              "profit_factor": round(wins / loss, 2) if loss else None, "by_group": by}})
            closed_all += done
        watch = []
        for m, c in sorted(self.coins.items(), key=lambda kv: -((kv[1].get("curve") or {}).get("real_sol") or 0))[:25]:
            cv = c.get("curve") or {}
            why = ("zmigrowała" if c.get("complete_ts") else
                   f"{cv.get('real_sol', 0):.1f} SOL w krzywej ({cv.get('progress', 0) * 100:.1f}%)" + (f"; zobaczona powyżej {sorted(c['seen_above'])} — bez wejścia" if c["seen_above"] else ""))
            watch.append({"rank": len(watch) + 1, "mint": m, "chain": SOL_CHAIN, "symbol": c["symbol"], "age_h": (now - c["created"]) / 3600,
                          "mc": c.get("mc"), "holders": c.get("holders"), "buy": bool(c["crossed"]) and not c.get("complete_ts"),
                          "why_not": [why], "complete": bool(c.get("complete_ts"))})
        return {"updated_at_ms": int(now * 1000), "mode": "NA SUCHO", "started": self.st["started"], "bot": self.NAME,
                "title": f"Bot KRZYWA {self.pct:g}% — wejście tuż przed migracją" if self.pct else "Bot KRZYWA — wejście blisko migracji",
                "entry_rule": (f"krzywa pump.fun przekracza {self.pct:g}% postępu" if self.pct else "krzywa pump.fun przekracza próg SOL (30/45/60/70)")
                + (" (wszystkie waluty krzywej: SOL, USDC, wBTC, inne monety)" if self.all_quotes else "")
                + (" + Raydium LaunchLab z list pump.fun (postęp z listy, ceny Jupitera)" if self.launchlab else "")
                + " • wyjście +50%/−30%/30 min, ruchomy cel albo przez migrację",
                "watch": watch, "res": "krzywa", "tracked": len(self.coins), "interval_s": self.a.interval, "price_sources": dict(self.src),
                "counts": dict(self.cnt),
                "sim": {"latency_s": self.a.latency_s, "fee_sol": self.a.fee_lamports / LAMPORTS, "curve_fee_bps": self.a.curve_fee_bps,
                        "static": True, "quote_prices": 1},
                "strategies": strategies,
                "live": {"mode": "NA SUCHO", "why_dry": "symulacja krzywej", "wallet": None, "sol_balance": None, "sol_usd": su, "stake_usd": self.a.stake,
                         "running": True, "stop": False, "daily_loss_usd": None, "max_buys_day": None, "max_open": None,
                         "open": sum(len(s["open"]) for s in self.st["strategies"].values()), "buys_today": None, "pnl_today_usd": None,
                         "pnl_total_usd": round(sum(closed_all), 2), "closed": len(closed_all), "wins": sum(1 for x in closed_all if x > 0),
                         "blocked": 0, "retry": [], "failed": [], "pending": [],
                         "equity_usd": round(sum(x["live_stats"]["equity_usd"] for x in strategies), 2)}}

    def save(self, now):
        self.state_path.with_suffix(".tmp").write_text(json.dumps(self.st), encoding="utf-8")
        os.replace(self.state_path.with_suffix(".tmp"), self.state_path)
        p = self.dir / f"{self.NAME}_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps(self.summary(now)), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)

    def maybe_reset(self, now):
        f = self.dir / f"{self.NAME}_RESET"
        if not f.exists():
            return
        f.unlink()
        arch = self.dir / "archive" / f"{self.NAME}-{time.strftime('%Y%m%d-%H%M%S')}"
        arch.mkdir(parents=True, exist_ok=True)
        for q in (self.state_path, self.dir / f"{self.NAME}_summary.json"):
            if q.exists():
                os.replace(q, arch / q.name)
        self.st = {"started": int(now), "strategies": {}}
        self.init_strats()
        self.queue = []
        log(f"[{self.NAME}] wyniki wyczyszczone - poprzednie w {arch}")

    def step(self):
        now = self.clock()
        self.maybe_reset(now)
        self.starts(now)
        self.board(now)
        self.scan(now)
        self.run_queue(now)
        self.manage(now)
        self.run_queue(now)
        self.save(now)

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                log(f"blad cyklu bota krzywej: {type(e).__name__}: {e}")
            time.sleep(self.a.interval)


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="paper_trading")
    ap.add_argument("--name", default="curvesim", help="nazwa bota (pliki {name}_state/summary.json)")
    ap.add_argument("--progress-entry", type=float, default=0.0,
                    help="wariant: wejscie przy tylu %% postepu krzywej (np. 98) zamiast progow SOL 30/45/60/70")
    ap.add_argument("--exit-liq-usd", type=float, default=3000.0, help="warianty L/N: pula ponizej tylu USD = plynnosc wycofana")
    ap.add_argument("--liq-check-s", type=float, default=60.0, help="co ile s odczyt plynnosci puli trzymanej monety")
    ap.add_argument("--exits", default="PTMBH", help="przy --progress-entry: warianty wyjscia (P T M B H Z)")
    ap.add_argument("--all-quotes", action="store_true", help="tez krzywe pump.fun w innej walucie niz SOL (USDC, wBTC, inne monety)")
    ap.add_argument("--launchlab", action="store_true", help="tez monety Raydium LaunchLab z list pump.fun (postep z listy, ceny Jupitera)")
    ap.add_argument("--max-overshoot-pct", type=float, default=1.5, help="przy --progress-entry: wejscie tylko, gdy przejscie widziane najwyzej tyle pkt %% powyzej")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--board-every", type=float, default=4.0)
    ap.add_argument("--max-coin-age-min", type=float, default=120.0, help="tylko monety mlodsze niz tyle minut od startu")
    ap.add_argument("--slow-every", type=float, default=10.0, help="co ile s odczyt krzywych monet ponizej --fast-from SOL")
    ap.add_argument("--fast-from", type=float, default=15.0, help="od tylu SOL w krzywej odczyt co --interval s")
    ap.add_argument("--max-overshoot", type=float, default=10.0, help="wejscie tylko, gdy przejscie progu widziane najwyzej tyle SOL powyzej")
    ap.add_argument("--stake", type=float, default=5.0)
    ap.add_argument("--latency-s", type=float, default=2.0)
    ap.add_argument("--fee-lamports", type=int, default=110000, help="oplata transakcji + napiwek (lamporty)")
    ap.add_argument("--curve-fee-bps", type=float, default=125.0, help="oplata krzywej pump.fun za strone")
    ap.add_argument("--quote-every-s", type=float, default=4.0)
    ap.add_argument("--rpc-url", default=os.environ.get("SOLANA_RPC") or "https://api.mainnet-beta.solana.com")
    ap.add_argument("--rpc-timeout-s", type=float, default=6.0)
    ap.add_argument("--jup-url", default="https://lite-api.jup.ag/swap/v1")
    ap.add_argument("--jup-price-url", default="https://lite-api.jup.ag/price/v3")
    ap.add_argument("--slippage-bps", type=int, default=1000)
    ap.add_argument("--live", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--keypair", default="", help=argparse.SUPPRESS)
    return ap


def main():
    a = parser().parse_args()
    a.live = False
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log("start bota krzywej (symulacja realna, bez transakcji)")
    CurveBot(d, a).run()


if __name__ == "__main__":
    main()
