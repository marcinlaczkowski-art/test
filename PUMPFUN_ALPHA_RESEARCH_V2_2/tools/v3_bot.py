"""
Bot V3 (symulacja realna, bez kluczy i bez transakcji) - szybkie wejscia tuz po migracji z ochrona przed zrzutem.

Monety: wszystkie migracje na Solanie (lista 'graduated' pump.fun co --board-every s; wyniki osobno pump.fun / inne).
Dane: transakcje monety z pump.fun (z adresami portfeli) co ~2 s dla kandydatek i trzymanych monet.

Wejscia (dla kazdej monety jedno sprawdzenie na wariant):
  A  'migracja'  - 2..8 s po migracji: >= 3 roznych kupujacych, najwiekszy <= 50% kupna; wyjscie, gdy po 10 s brak wzrostu,
  B  'potwierdzenie' - 30..45 s po migracji: cena >= +20% od 5. sekundy albo obrot >= 5 SOL; >= 15 kupujacych, najwiekszy <= 25%.
Filtry wspolne: tworca niczego nie sprzedal; brak portfeli z czarnej listy (tworca albo >= 2 z pierwszych 20 kupujacych);
nazwa nie zrzucona w ostatnich 24 h; wplyw na cene <= 2% (inaczej mniejsza stawka); natychmiastowa sprzedaz musi oddac >= 90%
(oplaty pul + poslizg - drogie poczatki pul Meteora).
Wyjscia (wariant): R - +50% albo 120 s; M - polowa przy spadku naplywu nowych kupujacych o 30% od szczytu, calosc gdy po spadku
>= 10% sprzedaz przewaza (kupno/sprzedaz < 0.8 w 10 s), maks. 5 min; S - 45% przy +25%, 45% przy +50%, po pierwszej sprzedazy
reszta przy powrocie do ceny kupna, 10% 'na loterie' do zrzutu albo 30 min.
Wszystkie: natychmiastowe wyjscie przed zrzutem - sprzedaje tworca, ktorys z 10 najwiekszych wczesnych kupujacych, albo >= 3 podobne
(+-15%) sprzedaze >= 0.2 SOL z roznych portfeli w 60 s (rozdzielanie podazy); sprzedaz alarmowa z wyzszym napiwkiem.
Ochrona kapitalu (osobno dla kazdego wariantu): kapital 1 SOL, dzienny limit straty 10%, maks. 5 otwartych, 3 straty z rzedu -> 30 min
pauzy. Stawka: $5; po >= 100 transakcjach z wynikiem istotnie > 0 - pol Kelly (maks. 2x); dobre portfele wsrod kupujacych x1.25.
Pamiec portfeli (wallet_memory.json): po zrzucie/stracie >= 50% tworca, najwieksi wczesni kupujacy i sprzedajacy w zrzucie -> czarna
lista (7 dni); po zysku >= 50% pierwsi kupujacy -> dobra lista.

  python tools/v3_bot.py --dir paper_trading
"""
import argparse
import json
import math
import os
import statistics
import urllib.request
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import net_stats  # noqa: E402
from tools.grad_bot import PoolCache, norm_name  # noqa: E402
from tools.hold_bot import PF, is_pump, log, stats  # noqa: E402
from tools.live_bot import CachedGet, day_start, group  # noqa: E402
from tools.live_exec import WSOL, Executor  # noqa: E402

LAMPORTS = 10 ** 9
SEED = Path(__file__).resolve().parent.parent / "data" / "wallet_memory_seed.json"  # tools/build_wallet_seed.py
DETAILS = Path(__file__).resolve().parent.parent / "data" / "dump_wallets.json"


def top_dumpers(paths, n=25):
    """Najaktywniejsze portfele z listy zrzucajacych (pliki szczegolow z repozytorium i z serwera) - do strony."""
    W = {}
    for p in paths:
        try:
            for a, v in (json.loads(Path(p).read_text(encoding="utf-8")).get("wallets") or {}).items():
                w = W.setdefault(a, {"coins": {}, "sold_sol": 0.0, "roles": set()})
                for c in v.get("coins", []):
                    w["coins"][c["mint"]] = c.get("symbol") or c["mint"][:6]
                w["sold_sol"] = max(w["sold_sol"], v.get("sold_sol", 0))
                w["roles"] |= set(v.get("roles", []))
        except (OSError, ValueError):
            continue
    rows = [{"wallet": a, "n_coins": len(w["coins"]), "sold_sol": round(w["sold_sol"], 2), "roles": sorted(w["roles"]),
             "coins": list(w["coins"].values())[:6]} for a, w in W.items()]
    return sorted(rows, key=lambda r: (-r["n_coins"], -r["sold_sol"]))[:n]
POST_VENUES = ("pump_amm", "meteora_damm_v2")
SOL_CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
ENTRIES = {"A": "migracja (2–8 s)", "B": "potwierdzenie (+30 s)", "C": "późny ruch (2–10 min, cena rośnie w 3 min)"}
C_WINDOW, C_EVERY, C_MOM_MAX = (120, 600), 15.0, 1.0  # wejscie C: okno po migracji (s), co ile s sprawdzamy, maks. wzrost w 3 min
EXITS = {"R": "+50% albo 2 min", "M": "mikrostruktura (napływ kupujących)", "S": "skalowanie +25/+50% + 10% na loterię"}
STRATS = {f"{e}{x}": f"{ENTRIES[e]} — {EXITS[x]}" for e in ("A", "B") for x in EXITS}
STRATS["BR0"] = f"{ENTRIES['B']} — {EXITS['R']} — BEZ wyjścia przed zrzutem (kontrola)"
# polaczenie: wejscie C (pozny ruch, jak Swieze PumpSwap / gradpart) albo B z wyjsciem mikrostruktury (BM - male straty);
# warianty z dluzszym limitem czasu (30 min zamiast 5) - miejsce na duze wzrosty
MICRO_LIMITS = {"AM": 300, "BM": 300, "CM": 300, "CM30": 1800, "BM30": 1800, "BM30T": 1800, "BMI": 300}
# BM30T = BM30 + polowa pozycji przy +110% (zwraca wejscie i koszty), reszta dalej wg mikrostruktury
MICRO_TP = {"BM30T": 1.1}
# BMI ("BM-inne") = BM tylko na monetach spoza pump.fun (Meteora, Raydium...) - w obu Botach V3 BM zarabial tylko na nich
NONPUMP_ONLY = {"BMI"}
for _k in ("CM", "CM30", "BM30", "BM30T", "BMI"):
    STRATS[_k] = (f"{ENTRIES[_k[0]]} — {EXITS['M']}" + (f", limit {MICRO_LIMITS[_k] // 60} min" if MICRO_LIMITS[_k] != 300 else "")
                  + (f", połowa przy +{MICRO_TP[_k]:.0%}" if _k in MICRO_TP else "")
                  + (" — tylko monety spoza pump.fun" if _k in NONPUMP_ONLY else ""))
PART_LIMITS = {"BP2": 120, "BP5": 300, "BP30": 1800, "BP60": 3600, "CP60": 3600}  # czesci +50/+100/+150%, reszta po limicie czasu
# 'polowanie na najwyzszy zysk': wejscie A (migracja 2-8 s) + ruchomy cel, najpozniej po 5/30/60 min
TRAIL_LIMITS = {"AT5": 300, "AT30": 1800, "AT60": 3600, "BT5": 300, "BT30": 1800, "CT30": 1800}  # BT/CT: wejscie B / C z ruchomym celem
TRAIL_ARM, TRAIL_DROP, TRAIL_FLOOR = 0.20, 0.20, 0.10  # od +20% ruchomy cel: sprzedaz przy -20% od szczytu, nie nizej niz +10%
# ruchomy cel (30 min), a po zyskownej sprzedazy obserwacja trendu i ponowne wejscia na dolkach z drabina +10/+20/+30%
DIP_KEYS = {"AD30": "A", "BD30": "B"}
DIP = {"drop": 0.20, "rebound": 0.05, "ratio": 1.2, "fresh_s": 30, "window_s": 3600, "max_cycles": 5,
       "ladder": ((0.10, 1 / 3), (0.20, 1 / 3), (0.30, 1.0)), "stop": 0.15, "ladder_max_s": 600}
for _k, _s in PART_LIMITS.items():
    STRATS[_k] = f"{ENTRIES[_k[0]]} — 1/3 przy +50%, 1/3 przy +100%, reszta przy +150% albo po {_s // 60} min"
for _k, _s in TRAIL_LIMITS.items():
    STRATS[_k] = f"{ENTRIES[_k[0]]} — ruchomy cel (od +20%, −20% od szczytu) albo po {_s // 60} min"
for _k, _e in DIP_KEYS.items():
    STRATS[_k] = f"{ENTRIES[_e]} — ruchomy cel, potem ponowne wejścia na dołkach (+10/+20/+30%)"
# porownanie pierwotne (zadeklarowane przed startem, reports/V3_PREREGISTRATION.md): BR vs BR0, lacznie pump.fun + inne
PRIMARY = ("BR", "BR0")


# ---------------------------------------------------------------- transakcje i cechy (czyste funkcje)

def parse_trades(raw, sol_usd):
    out = []
    for t in (raw or {}).get("trades") or []:
        try:
            tok = int(t["baseAmount"]["raw"]) / 10 ** t["baseAmount"]["decimals"]
            q = int(t["quoteAmount"]["raw"]) / 10 ** t["quoteAmount"]["decimals"]
        except (KeyError, TypeError, ValueError):
            continue
        if tok <= 0:
            continue
        usd = float(t.get("valueUsd") or 0) or (q * sol_usd if (t.get("quote") or {}).get("id", WSOL) == WSOL else 0)
        px = float(t["priceUsd"]) if t.get("priceUsd") else (usd / tok if usd else None)
        out.append({"key": f"{t.get('txId')}:{t.get('legIndex', 0)}:{t.get('eventIndex', 0)}", "ts": t["blockTimeMs"] / 1000,
                    "side": t.get("side"), "venue": t.get("venue"), "tok": tok, "sol": usd / sol_usd if sol_usd else 0, "usd": usd,
                    "px": px, "trader": (t.get("trader") or {}).get("address")})
    return out


def features(trades, t0, creator, now):
    """Cechy monety po migracji (t0) do chwili now: kupujacy, dominacja najwiekszego, sprzedaz tworcy, zmiana ceny, obrot."""
    post = [t for t in trades if t["venue"] in POST_VENUES and t0 - 1 <= t["ts"] <= now]
    buys = [t for t in post if t["side"] == "buy"]
    by = {}
    for t in buys:
        by[t["trader"]] = by.get(t["trader"], 0) + t["sol"]
    tot = sum(by.values())
    priced = [t for t in post if t["px"] and t["usd"] >= 1.0]
    p5 = next((t["px"] for t in reversed(priced) if t["ts"] <= t0 + 5), priced[0]["px"] if priced else None)
    return {"buyers": len(by), "top_share": max(by.values()) / tot if tot else 1.0, "buy_sol": tot,
            "vol_sol": sum(t["sol"] for t in post),
            "creator_sold": any(t["side"] == "sell" and creator and t["trader"] == creator for t in trades),
            "mom": (priced[-1]["px"] / p5 - 1) if priced and p5 else None,
            "early": [a for a, _ in sorted(by.items(), key=lambda kv: -kv[1])][:10],
            "first20": list(dict.fromkeys(t["trader"] for t in sorted(buys, key=lambda t: t["ts"])))[:20]}


def dump_signal(trades, since, creator, early, price_move=None, is_fresh=None):
    """Powod wyjscia przed zrzutem albo None. Trzy niezalezne wyzwalacze (kazdy wystarcza):
    T1 - tworca sprzedal cokolwiek;
    T2 - >= 3 z 10 najwiekszych wczesnych kupujacych sprzedalo w oknie 15 s;
    T3 - >= 5 roznych portfeli, kazdy >= 0.15 SOL, w oknie 30 s, gdy cena jest w granicach +-5% od wejscia (price_move), i >= 3 z nich
         to swieze portfele (is_fresh: pierwsza transakcja < 5 min temu) - wzorzec rozdzielania podazy tworcy (BUFFETT)."""
    sells = sorted((t for t in trades if t["side"] == "sell" and t["ts"] >= since), key=lambda t: t["ts"])
    for t in sells:
        if creator and t["trader"] == creator:
            return "T1: sprzedaje twórca"
    es = [t for t in sells if t["trader"] in early]
    for i, t in enumerate(es):
        if len({u["trader"] for u in es[i:] if u["ts"] - t["ts"] <= 15}) >= 3:
            return "T2: 3 duzi wcześni kupujący sprzedają w 15 s"
    if price_move is not None and abs(price_move) > 0.05:
        return None
    big = [t for t in sells if t["sol"] >= 0.15]
    for i, t in enumerate(big):
        win = {u["trader"] for u in big[i:] if u["ts"] - t["ts"] <= 30}
        if len(win) >= 5:
            fresh = [a for a in list(win)[:8] if is_fresh and is_fresh(a)] if is_fresh else list(win)
            if len(fresh) >= 3:
                return f"T3: {len(win)} portfeli sprzedaje ≥ 0,15 SOL w 30 s przy płaskiej cenie ({len(fresh)} świeżych)"
    return None


def find_dip(trades, since, ref_px, now, drop=0.20, rebound=0.05, ratio=1.2, fresh_s=30):
    """Dolek po realizacji zysku: od `since` cena miala szczyt, potem spadla o >= drop, a teraz odbija (>= rebound od dolka,
    dolek nie starszy niz fresh_s s), kupno przewaza nad sprzedaza w ostatnich 15 s (>= ratio) i cena nadal powyzej ceny pierwszego
    wejscia (ref_px - trend wzrostowy trwa). Zwraca {'peak','low','last','ratio'} albo None."""
    pts = [(t["ts"], t["px"]) for t in sorted(trades, key=lambda t: t["ts"]) if t["ts"] >= since and t["px"] and t["usd"] >= 1.0
           and t["venue"] in POST_VENUES]
    if len(pts) < 5:
        return None
    i_pk = max(range(len(pts)), key=lambda i: pts[i][1])
    peak = pts[i_pk][1]
    after = pts[i_pk:]
    i_lo = min(range(len(after)), key=lambda i: after[i][1])
    t_lo, low = after[i_lo]
    last = pts[-1][1]
    if low > peak * (1 - drop) or last < low * (1 + rebound) or now - t_lo > fresh_s or (ref_px and last < ref_px):
        return None
    r = buy_sell_ratio(trades, now - 15, now)
    if r < ratio:
        return None
    return {"peak": peak, "low": low, "last": last, "ratio": r}


def new_buyer_rate(trades, now, seen_before, window=10):
    """Nowi kupujacy (niewidziani wczesniej) w ostatnich `window` s."""
    seen = set(seen_before)
    n = 0
    for t in sorted(trades, key=lambda t: t["ts"]):
        if t["side"] != "buy" or t["venue"] not in POST_VENUES:
            continue
        if t["trader"] not in seen:
            seen.add(t["trader"])
            if now - window <= t["ts"] <= now:
                n += 1
    return n


def buy_sell_ratio(trades, t_from, t_to):
    b = sum(t["sol"] for t in trades if t["side"] == "buy" and t_from <= t["ts"] <= t_to)
    s = sum(t["sol"] for t in trades if t["side"] == "sell" and t_from <= t["ts"] <= t_to)
    return b / s if s else float("inf")


def kelly_stake(results, base, capital_usd, min_n=200):
    """Pol Kelly z wynikow (ulamki), gdy >= min_n i dolna granica sredniej (90%) > 0; inaczej stawka bazowa. Maks. 2x."""
    if len(results) < min_n:
        return base
    m, sd = statistics.mean(results), statistics.pstdev(results) or 1e-9
    if m - 1.64 * sd / math.sqrt(len(results)) <= 0:
        return base
    return max(base, min(2 * base, 0.5 * m / sd ** 2 * capital_usd))


# ---------------------------------------------------------------- pamiec portfeli

SYSTEM_PROGRAM = "11111111111111111111111111111111"


def top_wallet_share(rpc, mint):
    """Najwiekszy udzial podazy w jednym PORTFELU (wlasciciel konta tokena = zwykle konto systemowe; pule i konta programow -
    PDA bez konta albo konta innych programow - pomijane). -> (udzial, adres) albo (None, None) przy braku danych."""
    sup, _ = rpc("getTokenSupply", [mint, {"commitment": "confirmed"}])
    big, _ = rpc("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
    try:
        total = int(sup["value"]["amount"])
        rows = [(r["address"], int(r["amount"])) for r in big["value"][:8] if int(r["amount"]) > 0]
    except (KeyError, TypeError, ValueError):
        return None, None
    if not total or not rows:
        return None, None
    acc, _ = rpc("getMultipleAccounts", [[a for a, _ in rows], {"encoding": "jsonParsed", "commitment": "confirmed"}])
    try:
        owners = [((v or {}).get("data") or {}).get("parsed", {}).get("info", {}).get("owner") for v in acc["value"]]
    except (KeyError, TypeError, AttributeError):
        return None, None
    uniq = [o for o in dict.fromkeys(owners) if o]
    info, _ = rpc("getMultipleAccounts", [uniq, {"encoding": "base64", "commitment": "confirmed"}]) if uniq else ({"value": []}, None)
    try:
        wallet = {o: bool(v) and v.get("owner") == SYSTEM_PROGRAM for o, v in zip(uniq, info["value"])}
    except (KeyError, TypeError, AttributeError):
        return None, None
    held = {}
    for (a, amt), o in zip(rows, owners):
        if o and wallet.get(o):
            held[o] = held.get(o, 0) + amt
    if not held:
        return 0.0, ""
    o, amt = max(held.items(), key=lambda kv: kv[1])
    return amt / total, o


class Memory:
    def __init__(self, path, seed=None):
        self.path = path
        try:
            self.d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.d = {}
        for k in ("bad", "bad_creators", "good", "bad_names"):
            self.d.setdefault(k, {})
        if seed:
            self.merge_seed(seed)

    def merge_seed(self, path):
        """Startowa czarna lista z repozytorium (zrzuty z danych historycznych): dopisuje brakujace wpisy z ich czasem zrzutu."""
        try:
            seed = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        n = 0
        for k in ("bad", "bad_creators"):
            for a, t in (seed.get(k) or {}).items():
                if a not in self.d[k]:
                    self.d[k][a] = t
                    n += 1
        return n

    def prune(self, now):
        """Tworcy - 90 dni; portfele wczesnych kupujacych i sprzedajacych w zrzucie - 30 dni (zrzucil raz != zrzuca zawsze); nazwy - 24 h."""
        self.d["bad_creators"] = {a: t for a, t in self.d["bad_creators"].items() if now - t < 90 * 86400}
        self.d["bad"] = {a: t for a, t in self.d["bad"].items() if now - t < 30 * 86400}
        self.d["bad_names"] = {n: t for n, t in self.d["bad_names"].items() if now - t < 86400}

    def block(self, creator, first20, symbol):
        if creator and creator in self.d["bad_creators"]:
            return "twórca na czarnej liście (wcześniejszy zrzut)"
        if sum(1 for a in first20 if a in self.d["bad"]) >= 2:
            return "wśród pierwszych kupujących portfele z wcześniejszych zrzutów"
        nm = norm_name(symbol)
        if nm and nm in self.d["bad_names"]:
            return f"nazwa {symbol} zrzucona w ostatnich 24 h"
        return None

    def good_count(self, first20):
        return sum(1 for a in first20 if self.d["good"].get(a, 0) >= 1)

    def learn(self, coin, result, dumped, now):
        if dumped or result <= -0.5:
            if coin.get("creator"):
                self.d["bad_creators"][coin["creator"]] = now
            for a in [*coin.get("early", [])[:5], *coin.get("dumpers", [])]:
                if a:
                    self.d["bad"][a] = now
            nm = norm_name(coin.get("symbol"))
            if nm:
                self.d["bad_names"][nm] = now
        elif result >= 0.5:
            for a in coin.get("first20", []):
                if a:
                    self.d["good"][a] = self.d["good"].get(a, 0) + 1

    def save(self):
        self.path.with_suffix(".tmp").write_text(json.dumps(self.d), encoding="utf-8")
        os.replace(self.path.with_suffix(".tmp"), self.path)


# ---------------------------------------------------------------- bot

class V3Bot:
    NAME = "v3sim"

    def __init__(self, d, a, get=None, executor=None, clock=time.time):
        self.dir, self.a, self.clock = d, a, clock
        self.NAME = getattr(a, "name", None) or self.NAME
        self.get = get or CachedGet()
        self.ex = executor or Executor.from_args(a, {})
        # --no-blacklist (Bot V3 bez czarnej listy): wlasna pamiec, bez odrzucania monet - do porownania z glownym Botem V3
        self.mem = Memory(d / ("wallet_memory.json" if not getattr(a, "no_blacklist", False) else f"{self.NAME}_wallet_memory.json"),
                          None if getattr(a, "no_blacklist", False) else SEED)
        # kopie Bota V3 z czarna lista (np. V3-50): ta sama pamiec co glowny Bot V3, tylko odczyt (odswiezana co godzine) -
        # identyczna czarna lista w porownaniu i bez wyscigu zapisu jednego pliku
        self.mem_ro = not getattr(a, "no_blacklist", False) and self.NAME != "v3sim"
        self.state_path = d / f"{self.NAME}_state.json"
        self.st = {"started": int(clock()), "strategies": {}}
        try:
            self.st.update(json.loads(self.state_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        for k in STRATS:
            s = self.st["strategies"].setdefault(k, {})
            for f, v in (("open", []), ("closed", []), ("day", 0), ("day_pnl", 0.0), ("losses_row", 0), ("pause_until", 0), ("blocked", {}),
                         ("dipwatch", {})):
                s.setdefault(f, v)
            s["key"] = k
        self.coins, self.queue, self.next_board, self.src = {}, [], 0.0, {"trades": 0, "quote": 0}
        self.fresh_cache = {}

    # --- dane
    def sol_usd(self):
        return self.ex.sol_usd() or 72.0

    def live_migrations(self, now):
        """Migracje na zywo z uslugi wezla (tools/chain_feed.py, strumien PumpPortal) - moneta na liscie w ~1 s po migracji,
        zanim pojawi sie na liscie pump.fun (ok. 20 s) - okno wejscia A (2-8 s) nie jest przegapiane. Tworca i nazwa - z listy pozniej."""
        if not self.a.feed_url:
            return
        try:
            with urllib.request.urlopen(f"{self.a.feed_url}/migrations?since={getattr(self, 'mig_since', now - 60)}", timeout=2) as r:
                rows = json.load(r).get("migrations") or []
        except Exception:  # noqa: BLE001
            return
        for m in rows:
            self.mig_since = max(getattr(self, "mig_since", 0), m["ts"])
            if m["mint"] in self.coins or now - m["ts"] > self.a.max_age_s:
                continue
            self.coins[m["mint"]] = {"mint": m["mint"], "t0": m["ts"], "creator": None, "symbol": None, "pool": None, "grp": group(m["mint"]),
                                     "trades": {}, "done": set(), "why": {}, "seen_buyers": set(), "live": True}
            self.src["live_migrations"] = self.src.get("live_migrations", 0) + 1

    def board(self, now):
        self.live_migrations(now)
        if now < self.next_board:
            return
        self.next_board = now + self.a.board_every
        j = self.get(f"{PF}/coins/boards/graduated?limit=60")
        for c in (j or {}).get("coins") or [] if isinstance(j, dict) else []:
            t0 = (c.get("graduated_timestamp") or 0) / 1000
            known = self.coins.get(c.get("mint"))
            if known and known.get("live") and known.get("creator") is None:  # moneta z migracji na zywo: tworca i nazwa z listy
                known.update(creator=c.get("creator"), symbol=(c.get("symbol") or "").strip() or None)
            if not str(c.get("chain_id", "")).startswith("solana") or not t0 or now - t0 > self.a.max_age_s or known:
                continue
            pool, venue = PoolCache.shared(self.get)(c, t0, now)
            if venue == "pump_amm" or c.get("program") == "pump":
                is_pump(c)  # pump.fun takze bez koncowki "pump" w adresie
            if not pool:
                continue
            self.coins.setdefault(c["mint"], {"mint": c["mint"], "t0": t0, "creator": c.get("creator"), "symbol": (c.get("symbol") or "").strip() or None,
                                              "pool": pool, "grp": group(c["mint"]), "trades": {}, "done": set(), "why": {}, "seen_buyers": set()})

    def refresh_trades(self, coin):
        j = self.get(f"{PF}/trades/{SOL_CHAIN}/{coin['mint']}?limit=100")
        self.src["trades"] += 1
        for t in parse_trades(j, self.sol_usd()):
            coin["trades"].setdefault(t["key"], t)

    def fresh_wallet(self, addr, now):
        """Portfel 'swiezy': < 20 transakcji w historii i najstarsza nie wczesniej niz 5 min temu (zapamietane na 10 min)."""
        hit = self.fresh_cache.get(addr)
        if hit and now - hit[0] < 600:
            return hit[1]
        if getattr(self, "rpc_budget", 1.0) <= 0:  # limit czasu wezla w tym cyklu wyczerpany - nie wiemy (sprawdzimy w kolejnym)
            if hasattr(self, "perf"):
                self.perf["rpc_skipped"] = self.perf.get("rpc_skipped", 0) + 1
            return False
        t = time.time()
        r, _ = self.ex.rpc("getSignaturesForAddress", [addr, {"limit": 20}]) if hasattr(self.ex, "rpc") else (None, None)
        self.rpc_budget = getattr(self, "rpc_budget", 1.0) - (time.time() - t)
        fresh = None
        if isinstance(r, list) and r:
            fresh = len(r) < 20 and min(x.get("blockTime") or now for x in r) >= now - 300
        self.fresh_cache[addr] = (now, bool(fresh))
        return bool(fresh)

    # --- log wszystkich kandydatek (shadow): decyzja, powod, cechy - do kalibracji filtrow takze na odrzuconych
    def shadow(self, row):
        sub = "v3_shadow" if self.NAME == "v3sim" else f"{self.NAME}_shadow"
        p = self.dir / "research" / sub / f"{time.strftime('%Y-%m-%d', time.gmtime(row['ts']))}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    # --- wejscia
    def candidates(self, now):
        held = {p["mint"] for s in self.st["strategies"].values() for p in s["open"]} | \
            {m for s in self.st["strategies"].values() for m in s.get("dipwatch", {})}
        for s in self.st["strategies"].values():  # po restarcie: trzymane monety dalej obserwowane (wyjscie przed zrzutem)
            for p in s["open"]:
                self.coins.setdefault(p["mint"], {"mint": p["mint"], "t0": p.get("t0", p["entry_ts"]), "creator": p.get("creator"), "symbol": p.get("symbol"),
                                                  "pool": None, "grp": group(p["mint"]), "trades": {}, "done": {"A", "B"}, "why": {},
                                                  "seen_buyers": set(), "early": p.get("early", [])})
        for m, c in list(self.coins.items()):
            age = now - c["t0"]
            if age > self.a.max_age_s and m not in held and not any(q["mint"] == m for q in self.queue):
                del self.coins[m]
                continue
            c_due = C_WINDOW[0] <= age <= C_WINDOW[1] and "C" not in c["done"] and now >= c.get("c_next", 0)
            want = (2 <= age <= 8 and "A" not in c["done"]) or (30 <= age <= 45 and "B" not in c["done"]) or m in held or c_due
            if want:
                self.refresh_trades(c)
            for e, lo, hi in (("A", 2, 8), ("B", 30, 45)):
                if hi < age <= hi + 120 and e not in c["done"] and e not in c.setdefault("missed", set()) and hasattr(self, "perf"):
                    c["missed"].add(e)  # okno przegapione (wolny cykl albo moneta zobaczona za pozno)
                    self.perf["missed"][e] += 1
                if lo <= age <= hi and e not in c["done"]:
                    c["done"].add(e)
                    why = self.entry_check(c, e, now)
                    c["why"][e] = why
                    f = c.get("feat") or {}
                    self.shadow({"ts": round(now, 1), "kind": "check", "entry": e, "mint": m, "symbol": c["symbol"], "grp": c["grp"],
                                 "t0": c["t0"], "age_s": round(age, 1), "creator": c["creator"], "pass": not why, "why": why,
                                 **{k: f.get(k) for k in ("buyers", "top_share", "buy_sol", "vol_sol", "mom", "creator_sold")},
                                 "first20": f.get("first20", [])[:20]})
                    if not why:
                        for k in STRATS:
                            if k[0] == e:
                                self.try_enter(k, c, now)
            if c_due:  # wejscie C: kilka prob w oknie, wejscie przy pierwszej spelnionej; log - przy wejsciu albo na koniec okna
                c["c_next"] = now + C_EVERY
                why = self.entry_check(c, "C", now)
                last = age + C_EVERY > C_WINDOW[1]
                if not why or last:
                    c["done"].add("C")
                c["why"]["C"] = why
                if not why or last:
                    f = c.get("feat") or {}
                    self.shadow({"ts": round(now, 1), "kind": "check", "entry": "C", "mint": m, "symbol": c["symbol"], "grp": c["grp"],
                                 "t0": c["t0"], "age_s": round(age, 1), "creator": c["creator"], "pass": not why, "why": why,
                                 **{k: f.get(k) for k in ("buyers", "top_share", "buy_sol", "vol_sol", "mom", "creator_sold")},
                                 "mom3": c.get("mom3"), "first20": f.get("first20", [])[:20]})
                if not why:
                    for k in STRATS:
                        if k[0] == "C":
                            self.try_enter(k, c, now)

    def entry_check(self, c, e, now):
        why = self.entry_rules(c, e, now)
        if why is None and getattr(self.a, "max_holder_share", 0) > 0:
            why = self.holder_block(c, now)
        return why

    def holder_block(self, c, now):
        """--max-holder-share (Bot V3-50): jeden portfel (nie pula) trzyma >= tyle podazy -> bez wejscia. Monety Meteora 2-3.12 (PQC, QI,
        BUFFETT, ICON): portfel, ktory nie kupil w puli, sprzedawal naraz 90-92% podazy. Brak danych z RPC = bez wejscia."""
        hit = c.get("holder_chk")
        if hit and now - hit[0] < 30:
            return hit[1]
        share, who = top_wallet_share(self.ex.rpc, c["mint"])
        c["holder_share"] = share
        if share is None:
            why = "brak danych o posiadaczach (RPC)"
        elif share >= self.a.max_holder_share:
            why = f"jeden portfel ma {share:.0%} podaży ({who[:6]}…)"
        else:
            why = None
        c["holder_chk"] = (now, why)
        return why

    def entry_rules(self, c, e, now):
        tr = list(c["trades"].values())
        f = features(tr, c["t0"], c["creator"], now)
        c.update(early=f["early"], first20=f["first20"], feat=f)
        if f["creator_sold"]:
            return "twórca sprzedał"
        b = None if getattr(self.a, "no_blacklist", False) else self.mem.block(c["creator"], f["first20"], c["symbol"])
        if b:
            return b
        if e == "C":
            pts = [(t["ts"], t["px"]) for t in sorted(tr, key=lambda t: t["ts"]) if t["px"] and t["usd"] >= 1.0 and t["venue"] in POST_VENUES]
            p3 = next((px for ts, px in reversed(pts) if ts <= now - 180), pts[0][1] if pts else None)  # < 3 min po migracji: od migracji
            mom3 = pts[-1][1] / p3 - 1 if pts and p3 else None
            c["mom3"] = mom3
            if f["buyers"] < 15:
                return f"za mało kupujących ({f['buyers']} < 15)"
            if f["top_share"] > 0.25:
                return f"jeden portfel {f['top_share']:.0%} kupna"
            if mom3 is None:
                return "brak ceny sprzed 3 min"
            if mom3 <= 0:
                return f"cena nie rośnie ({mom3:+.0%} w 3 min)"
            if mom3 > C_MOM_MAX:
                return f"przegrzana ({mom3:+.0%} w 3 min)"
            return None
        if e == "A":
            if f["buyers"] < 3:
                return f"za mało kupujących ({f['buyers']})"
            if f["top_share"] > 0.5:
                return f"jeden portfel {f['top_share']:.0%} kupna"
            return None
        if f["buyers"] < 15:
            return f"za mało kupujących ({f['buyers']} < 15)"
        if f["top_share"] > 0.25:
            return f"jeden portfel {f['top_share']:.0%} kupna"
        if not ((f["mom"] is not None and f["mom"] >= 0.2) or f["vol_sol"] >= 5):
            return f"brak potwierdzenia (cena {f['mom'] or 0:+.0%}, obrót {f['vol_sol']:.1f} SOL)"
        return None

    def guards(self):
        """Opis ochrony kapitalu; --pause-s 0 / --daily-loss-frac 0 = wylaczone (zbieranie danych - ciagle porownanie strategii)."""
        g = [f"dzienny limit straty {self.a.daily_loss_frac:.0%}" if self.a.daily_loss_frac > 0 else "bez dziennego limitu straty",
             f"maks. {self.a.max_open} otwartych",
             f"3 straty z rzędu → {self.a.pause_s // 60:.0f} min pauzy" if self.a.pause_s > 0 else "bez pauzy po stratach"]
        return ", ".join(g)

    def risk_block(self, s, now):
        if self.a.pause_s > 0 and now < s["pause_until"]:
            return "pauza po 3 stratach z rzędu"
        if int(day_start(now)) != s["day"]:
            s["day"], s["day_pnl"] = int(day_start(now)), 0.0
        if self.a.daily_loss_frac > 0 and -s["day_pnl"] >= self.a.daily_loss_frac * self.a.capital_sol * self.sol_usd():
            return "dzienny limit straty"
        if len(s["open"]) + sum(1 for q in self.queue if q["strat"] is s and q["kind"] == "buy") >= self.a.max_open:
            return "limit otwartych pozycji"
        return None

    def try_enter(self, key, c, now, extra=None):
        s = self.st["strategies"][key]
        rb = "moneta z pump.fun" if key in NONPUMP_ONLY and c.get("grp") == "pump" else self.risk_block(s, now)
        if rb:
            s["blocked"][rb] = s["blocked"].get(rb, 0) + 1
            return
        res = [p["live"]["result"] for p in s["closed"] if (p.get("live") or {}).get("result") is not None]
        stake = kelly_stake(res, self.a.stake, self.a.capital_sol * self.sol_usd())
        if self.mem.good_count(c.get("first20", [])) >= 2:
            stake = min(2 * self.a.stake, stake * 1.25)
        self.queue.append({"due": now + self.a.latency_s, "kind": "buy", "strat": s, "key": key, "mint": c["mint"], "stake": stake, "decided": now,
                           **(extra or {})})

    # --- wykonanie (symulacja: wycena Jupitera w chwili wykonania)
    def do_buy(self, q, now):
        c, s = self.coins.get(q["mint"]), q["strat"]
        if not c:
            return
        su = self.sol_usd()
        lam = int(q["stake"] / su * LAMPORTS)
        quote = self.ex.quote(WSOL, c["mint"], lam)
        if quote and float(quote.get("priceImpactPct") or 0) > self.a.max_impact:  # za duzy wplyw - polowa stawki
            lam //= 2
            quote = self.ex.quote(WSOL, c["mint"], lam)
        if not quote or float(quote.get("priceImpactPct") or 0) > self.a.max_impact:
            s["blocked"]["wpływ na cenę > 2%"] = s["blocked"].get("wpływ na cenę > 2%", 0) + 1
            return
        tokens = int(quote["outAmount"])
        back = self.ex.quote(c["mint"], WSOL, tokens)
        rt = int(back["outAmount"]) / lam if back else 0.0
        self.shadow({"ts": round(now, 1), "kind": "exec", "strategy": q["key"], "mint": c["mint"], "grp": c["grp"], "stake_sol": lam / LAMPORTS,
                     "impact": float(quote.get("priceImpactPct") or 0), "roundtrip": round(rt, 4), "effective_cost": round(1 - rt, 4),
                     "decision_delay_s": round(now - q["decided"], 2)})
        if not back or int(back["outAmount"]) < lam * self.a.min_roundtrip:
            s["blocked"]["drogie wejście (opłaty/poślizg)"] = s["blocked"].get("drogie wejście (opłaty/poślizg)", 0) + 1
            return
        dec = self.ex.decimals(c["mint"])
        self.open_position(s, c, q, now, lam + self.a.fee_lamports, tokens, dec, float(quote.get("priceImpactPct") or 0), su, "NA SUCHO")

    def open_position(self, s, c, q, now, spent, tokens, dec, impact, su, mode, **live_extra):
        """Nowa pozycja po wykonanym kupnie (symulacja: z wyceny; bot LIVE: z faktycznej transakcji)."""
        fill = spent / LAMPORTS * su / (tokens / 10 ** dec)
        p = {"mint": c["mint"], "chain": SOL_CHAIN, "symbol": c["symbol"], "entry_ts": int(now), "entry": fill, "stake": spent / LAMPORTS * su,
             "last": fill, "last_ts": int(now), "max": fill, "min": fill, "unreal": 0.0, "why": self.why_text(c, q["key"]),
             "target": fill * (1.5 if q["key"][1] == "R" else 1.25), "levels": 0, "half_done": False, "dip": None, "vel_peak": 0,
             "since": now, "t0": c["t0"], "creator": c["creator"], "early": c.get("early", []),
             "live": {"mode": mode, "group": c["grp"], "sol_usd_entry": su, "sol_in": spent, "tokens": tokens, "tokens_left": tokens,
                      "dec": dec, "sol_out": 0, "refund": 0, "fill_entry": fill, "slip_entry": 0.0, "pnl_usd": None,
                      "fills": [{"ts": int(now), "side": "kupno", "sol": spent, "tokens": tokens, "impact": impact}], **live_extra}}
        if q.get("ladder"):
            p.update(ladder=True, cycle=q["cycle"], ref=q["ref"], first_ts=q["first_ts"],
                     why=f"dołek {q['cycle']}: spadek {q['dip']:.0%} od szczytu, odbicie, kupno/sprzedaż {q['ratio']:.1f}")
        else:
            p.update(first_ts=now)
        s["open"].append(p)
        return p

    def why_text(self, c, key):
        f = c.get("feat") or {}
        return (f"{ENTRIES[key[0]]}: {f.get('buyers', 0)} kupujących, największy {f.get('top_share', 0):.0%}, obrót {f.get('vol_sol', 0):.1f} SOL"
                + (f", cena {f['mom']:+.0%}" if f.get("mom") is not None else ""))

    def sell(self, s, p, frac, reason, now, emergency=False, final=False):
        lv = p["live"]
        amount = lv["tokens_left"] if final or frac >= 0.999 else int(lv["tokens"] * frac)
        amount = min(amount, lv["tokens_left"] - sum(q["amount"] for q in self.queue if q.get("pos") is p))
        if amount <= 0:
            return
        self.queue.append({"due": now + self.a.latency_s, "kind": "sell", "strat": s, "pos": p, "mint": p["mint"], "amount": amount,
                           "reason": reason, "emergency": emergency})
        if final or amount >= lv["tokens_left"]:
            p["closing"] = reason

    def do_sell(self, q, now):
        p, s = q["pos"], q["strat"]
        lv = p["live"]
        quote = self.ex.quote(p["mint"], WSOL, q["amount"])
        if not quote and getattr(self.ex, "transient", False) and q.get("tries", 0) < 60:  # limit zapytan / siec - ponawiamy, nie zero
            q.update(due=now + 2, tries=q.get("tries", 0) + 1)
            self.queue.append(q)
            return
        got = int(quote["outAmount"]) if quote else 0  # brak trasy = nikt nie kupi (pula pusta)
        got = max(0, got - self.a.fee_lamports - (self.a.emergency_tip_lamports if q["emergency"] else 0))
        lv["tokens_left"] -= q["amount"]
        lv["sol_out"] += got
        lv["fills"].append({"ts": int(now), "side": "sprzedaż", "sol": got, "tokens": q["amount"], "reason": q["reason"]})
        if lv["tokens_left"] <= 0 and p in s["open"]:
            self.close(s, p, q["reason"], now)

    def close(self, s, p, reason, now):
        lv = p["live"]
        su = self.sol_usd()
        lv["pnl_sol"] = lv["sol_out"] - lv["sol_in"]
        lv["pnl_usd"] = round(lv["pnl_sol"] / LAMPORTS * su, 4)
        lv["result"] = round(lv["pnl_sol"] / lv["sol_in"], 4)
        s["open"].remove(p)
        exit_px = lv["fills"][-1]["sol"] / LAMPORTS * su / (lv["fills"][-1]["tokens"] / 10 ** lv["dec"]) if lv["fills"][-1]["tokens"] else 0
        c = {**p, "exit_ts": int(now), "exit": exit_px, "result": lv["result"], "reason": reason}
        s["closed"] = ([c] + s["closed"])[:500]
        s["day_pnl"] += lv["pnl_usd"]
        s["losses_row"] = s["losses_row"] + 1 if lv["pnl_usd"] < 0 else 0
        if s["losses_row"] >= 3 and self.a.pause_s > 0:
            s["pause_until"], s["losses_row"] = now + self.a.pause_s, 0
        coin = self.coins.get(p["mint"]) or {"creator": None, "symbol": p.get("symbol")}
        self.mem.learn(coin, lv["result"], reason.startswith("zrzut"), now)
        if s.get("key") in DIP_KEYS:
            cyc = p.get("cycle", 0)
            first = p.get("first_ts", p["entry_ts"])
            if lv["pnl_usd"] > 0 and not reason.startswith("zrzut") and cyc < DIP["max_cycles"] and now - first < DIP["window_s"]:
                s["dipwatch"][p["mint"]] = {"since": now, "ref": p.get("ref") or p["live"]["fill_entry"], "cycle": cyc, "first_ts": first,
                                            "symbol": p.get("symbol")}
            else:
                s["dipwatch"].pop(p["mint"], None)

    # --- pozycje
    def manage(self, now):
        for key, s in self.st["strategies"].items():
            for p in list(s["open"]):
                if p.get("closing"):
                    # sprzedaz zlecona przed restartem (kolejka jest tylko w pamieci) - zlecamy ja ponownie, inaczej pozycja wisi
                    if not getattr(self.ex, "live", False) and not any(q.get("pos") is p for q in self.queue):
                        reason = p.pop("closing")
                        self.sell(s, p, 1.0, reason, now, emergency=reason.startswith("zrzut"), final=True)
                        self.requeued = getattr(self, "requeued", 0) + 1
                    continue
                c = self.coins.get(p["mint"])
                lv = p["live"]
                px = self.ex.exec_price(p["mint"], lv["tokens_left"], lv["dec"], self.a.quote_every_s)
                self.src["quote"] += 1
                if px:
                    p.update(last=px, last_ts=int(now), max=max(p["max"], px), min=min(p["min"], px))
                    toks = lv["tokens_left"] / 10 ** lv["dec"]
                    p["unreal"] = (lv["sol_out"] / LAMPORTS * self.sol_usd() + toks * px) / (lv["sol_in"] / LAMPORTS * self.sol_usd()) - 1
                tr = list(c["trades"].values()) if c else []
                held = now - p["since"]
                ds = None if key == "BR0" or not c else dump_signal(tr, p["since"], c["creator"], set(c.get("early", [])),
                                                                     p["last"] / p["entry"] - 1, lambda a: self.fresh_wallet(a, now))
                if ds:
                    if c:
                        c["dumpers"] = list({t["trader"] for t in tr if t["side"] == "sell" and t["ts"] >= p["since"] and t["sol"] >= 0.2})[:20]
                    self.sell(s, p, 1.0, f"zrzut: {ds}", now, emergency=True, final=True)
                    continue
                r = p["last"] / p["entry"] - 1
                ex = key[1]
                if p.get("ladder"):
                    self.ladder(s, p, r, held, now)
                elif key[0] == "A" and held >= 10 and p["levels"] == 0 and not p["half_done"] and r <= 0:
                    self.sell(s, p, 1.0, "brak kontynuacji po 10 s", now, final=True)
                elif ex == "R":
                    if r >= 0.5:
                        self.sell(s, p, 1.0, "cel +50%", now, final=True)
                    elif held >= 120:
                        self.sell(s, p, 1.0, "limit czasu 2 min", now, final=True)
                elif key in PART_LIMITS:
                    self.parts(s, p, r, held, now, PART_LIMITS[key])
                elif key in TRAIL_LIMITS or key in DIP_KEYS:
                    self.trail(s, p, r, held, now, TRAIL_LIMITS.get(key, 1800))
                elif ex == "M":
                    self.micro(s, p, c, tr, r, held, now, MICRO_LIMITS.get(key, 300), MICRO_TP.get(key))
                else:
                    self.scale(s, p, r, held, now)

    def micro(self, s, p, c, tr, r, held, now, limit=300, tp=None):
        if tp and not p.get("tp_done") and r >= tp:  # polowa tego, co zostalo, przy +tp; potem bez drugiej 'polowy' z napływu
            p["tp_done"] = p["half_done"] = True
            lv = p["live"]
            self.sell(s, p, 0.5 * lv["tokens_left"] / lv["tokens"], f"+{tp:.0%}: połowa (zwrot wejścia i kosztów)", now)
            return
        seen = {t["trader"] for t in tr if t["side"] == "buy" and t["ts"] < now - 10}
        v = new_buyer_rate(tr, now, seen)
        p["vel_peak"] = max(p["vel_peak"], v)
        if not p["half_done"] and p["vel_peak"] >= 3 and v <= 0.7 * p["vel_peak"] and r > 0:
            p["half_done"] = True
            self.sell(s, p, 0.5, "napływ kupujących −30% od szczytu: połowa", now)
            return
        if p["dip"] is None and p["last"] <= p["max"] * 0.9:
            p["dip"] = now
        if p["dip"] and now - p["dip"] >= 10:
            if buy_sell_ratio(tr, p["dip"], now) < 0.8:
                self.sell(s, p, 1.0, "spadek niewchłonięty (sprzedaż przeważa)", now, final=True)
                return
            p["dip"] = None
        if held >= limit:
            self.sell(s, p, 1.0, f"limit czasu {limit // 60} min", now, final=True)

    def trail(self, s, p, r, held, now, limit):
        """Polowanie na najwyzszy zysk: od +20% ruchomy cel - sprzedaz przy -20% od szczytu (nie nizej niz +10%), najpozniej po limicie."""
        peak = p["max"] / p["entry"] - 1
        if peak >= TRAIL_ARM:
            stop = max(p["entry"] * (1 + TRAIL_FLOOR), p["max"] * (1 - TRAIL_DROP))
            p["stop"] = stop
            if p["last"] <= stop:
                self.sell(s, p, 1.0, f"ruchomy cel (szczyt +{peak:.0%}, −20% od szczytu)", now, final=True)
                return
        if held >= limit:
            self.sell(s, p, 1.0, f"limit czasu {limit // 60} min", now, final=True)

    def ladder(self, s, p, r, held, now):
        """Pozycja z dolka: 1/3 przy +10%, 1/3 przy +20%, reszta przy +30%; strata -15% albo 10 min - calosc."""
        for lvl, (target, frac) in enumerate(DIP["ladder"]):
            if p["levels"] == lvl and r >= target:
                p["levels"] = lvl + 1
                self.sell(s, p, frac, f"dołek {p.get('cycle')}: +{target:.0%}" + (" (reszta)" if lvl == 2 else ""), now, final=lvl == 2)
                return
        if r <= -DIP["stop"]:
            self.sell(s, p, 1.0, f"dołek {p.get('cycle')}: strata −{DIP['stop']:.0%} (dołek się pogłębia)", now, final=True)
        elif held >= DIP["ladder_max_s"]:
            self.sell(s, p, 1.0, f"dołek {p.get('cycle')}: limit 10 min", now, final=True)

    def dips(self, now):
        """Obserwacja trendu po zyskownej sprzedazy: wykrycie dolka -> ponowne wejscie (drabina +10/+20/+30%); koniec obserwacji po
        zrzucie / sprzedazy tworcy, po 60 min od pierwszego wejscia albo po 5 cyklach."""
        for key in DIP_KEYS:
            s = self.st["strategies"][key]
            for m, w in list(s["dipwatch"].items()):
                c = self.coins.get(m)
                if not c:
                    continue
                if now - w["first_ts"] > DIP["window_s"] or w["cycle"] >= DIP["max_cycles"]:
                    s["dipwatch"].pop(m)
                    continue
                if any(p["mint"] == m for p in s["open"]) or any(q["mint"] == m and q["strat"] is s for q in self.queue):
                    continue
                tr = list(c["trades"].values())
                if dump_signal(tr, w["since"], c["creator"], set(c.get("early", []))):
                    s["dipwatch"].pop(m)
                    continue
                d = find_dip(tr, w["since"], w["ref"], now, DIP["drop"], DIP["rebound"], DIP["ratio"], DIP["fresh_s"])
                if d and not self.risk_block(s, now):
                    w["cycle"] += 1
                    self.try_enter(key, c, now, {"ladder": True, "cycle": w["cycle"], "ref": w["ref"], "first_ts": w["first_ts"],
                                                 "dip": 1 - d["low"] / d["peak"], "ratio": d["ratio"]})
                    w["since"] = now

    def parts(self, s, p, r, held, now, limit):
        """1/3 przy +50%, 1/3 przy +100%, reszta przy +150%; po limicie czasu sprzedaz reszty."""
        for lvl, (target, frac) in enumerate(((0.5, 1 / 3), (1.0, 1 / 3), (1.5, 1.0))):
            if p["levels"] == lvl and r >= target:
                p["levels"] = lvl + 1
                self.sell(s, p, frac, f"+{target:.0%}: {'reszta' if lvl == 2 else '1/3 pozycji'}", now, final=lvl == 2)
                return
        if held >= limit:
            self.sell(s, p, 1.0, f"limit czasu {limit // 60} min" + (f" (po {p['levels']}. realizacji)" if p["levels"] else ""), now, final=True)

    def scale(self, s, p, r, held, now):
        if p["levels"] == 0 and r >= 0.25:
            p["levels"] = 1
            self.sell(s, p, 0.45, "+25%: 45% pozycji", now)
        elif p["levels"] == 1 and r >= 0.5:
            p["levels"] = 2
            self.sell(s, p, 0.45, "+50%: 45% pozycji", now)
        elif p["levels"] == 1 and r <= 0:
            p["levels"] = 3
            lv = p["live"]
            keep = int(lv["tokens"] * 0.10)
            self.sell(s, p, max(0, lv["tokens_left"] - keep) / lv["tokens"], "powrót do ceny kupna: sprzedaż poza 10% na loterię", now)
        elif held >= 600:
            self.sell(s, p, 1.0, "loteria: limit 10 min", now, final=True)

    def run_queue(self, now):
        for q in sorted([q for q in self.queue if q["due"] <= now], key=lambda q: q["due"]):
            self.queue.remove(q)
            (self.do_buy if q["kind"] == "buy" else self.do_sell)(q, now)

    # --- zapis
    def summary(self, now):
        strategies, closed_all = [], []
        su = self.sol_usd()
        for k, s in self.st["strategies"].items():
            done = [c["live"]["pnl_usd"] for c in s["closed"]]
            by = {}
            for c in s["closed"]:
                g = by.setdefault(c["live"].get("group", "inne"), {"pnl_usd": 0.0, "closed": 0, "wins": 0})
                g["pnl_usd"] = round(g["pnl_usd"] + c["live"]["pnl_usd"], 2)
                g["closed"] += 1
                g["wins"] += c["live"]["pnl_usd"] > 0
            opn = [p["unreal"] * p["live"]["sol_in"] / LAMPORTS * su for p in s["open"]]
            st_ = stats(s["closed"], s["open"], self.a.stake)
            wins = sum(x for x in done if x > 0)
            loss = -sum(x for x in done if x < 0)
            strategies.append({"key": k, "name": STRATS[k], "active": True, "rules": {"text": self.rule_text(k), "take_profit": 0.5, "stake_usd": self.a.stake,
                                                                                         "cost_per_side": 0, "max_hold_h": None},
                               "stats": st_, "open": s["open"], "closed": s["closed"][:200],
                               "live_stats": {"pnl_usd": round(sum(done), 2), "closed": len(done), "wins": sum(1 for x in done if x > 0),
                                              "open_pnl_usd": round(sum(opn), 2), "open": len(opn), "equity_usd": round(sum(done) + sum(opn), 2),
                                              "profit_factor": round(wins / loss, 2) if loss else None, "by_group": by,
                                              "paused": now < s["pause_until"], "blocked": s["blocked"]}})
            closed_all += done
        watch = []
        for m, c in sorted(self.coins.items(), key=lambda kv: -kv[1]["t0"])[:25]:
            f = c.get("feat") or {}
            why = [w for w in c["why"].values() if w]
            watch.append({"rank": len(watch) + 1, "mint": m, "chain": SOL_CHAIN, "symbol": c["symbol"], "age_h": (now - c["t0"]) / 3600,
                          "grad_min": (now - c["t0"]) / 60, "holders": f.get("buyers"), "buy": any(v is None for v in c["why"].values()),
                          "why_not": why or (["czekam na 2/30 s po migracji"] if not c["why"] else []), "pool": c["pool"], "complete": True})
        return {"updated_at_ms": int(now * 1000), "mode": "NA SUCHO", "started": self.st["started"], "bot": self.NAME, "title": "Bot V3" + (" — bez czarnej listy" if getattr(self.a, "no_blacklist", False) else "")
                + (f"-{self.a.max_holder_share * 100:.0f} — bez monet z jednym portfelem ≥ {self.a.max_holder_share:.0%} podaży" if getattr(self.a, "max_holder_share", 0) > 0 else ""),
                "dump_wallets": getattr(self, "dumpers", []), "perf": getattr(self, "perf", None) and {**self.perf, "net": net_stats.snapshot()},
                "prereg": {"primary": list(PRIMARY), "text": "porównanie pierwotne: BR (z wyjściem przed zrzutem) vs BR0 (bez), łącznie pump.fun + inne; "
                           "pierwsza pełna doba = wybór wariantów, druga doba = holdout (bez zmian parametrów)"},
                "entry_rule": "wszystkie migracje Solany • wejścia A (2–8 s) i B (+30 s) • filtry portfeli • wyjście przed zrzutem"
                + (f" • bez wejścia, gdy jeden portfel ma ≥ {self.a.max_holder_share:.0%} podaży" if getattr(self.a, "max_holder_share", 0) > 0 else ""),
                "watch": watch, "res": "transakcje", "interval_s": self.a.interval, "price_sources": dict(self.src),
                "sim": {"latency_s": self.a.latency_s, "fee_sol": self.a.fee_lamports / LAMPORTS, "static": True, "quote_prices": 1},
                "strategies": strategies,
                "live": {"mode": "NA SUCHO", "why_dry": "symulacja Bot V3", "wallet": None, "sol_balance": None, "sol_usd": su, "stake_usd": self.a.stake,
                         "running": True, "stop": False, "daily_loss_usd": round(self.a.daily_loss_frac * self.a.capital_sol * su, 2),
                         "max_buys_day": None, "max_open": self.a.max_open, "open": sum(len(s["open"]) for s in self.st["strategies"].values()),
                         "buys_today": None, "pnl_today_usd": None, "pnl_total_usd": round(sum(closed_all), 2), "closed": len(closed_all),
                         "wins": sum(1 for x in closed_all if x > 0), "blocked": 0, "retry": [], "failed": [], "pending": [],
                         "equity_usd": round(sum(x["live_stats"]["equity_usd"] for x in strategies), 2),
                         "slippage_bps": self.a.slippage_bps, "max_entry_gap": None, "max_impact": self.a.max_impact,
                         "memory": {"bad": len(self.mem.d["bad"]), "good": len(self.mem.d["good"]), "bad_names": len(self.mem.d["bad_names"])}}}

    def rule_text(self, k):
        if k in TRAIL_LIMITS or k in DIP_KEYS:
            base = (f"wejście: {ENTRIES[k[0]]} • wyjście: ruchomy cel od +20% (sprzedaż przy −20% od szczytu, nie niżej niż +10%), najpóźniej po "
                    f"{TRAIL_LIMITS.get(k, 1800) // 60} min")
            if k in DIP_KEYS:
                base += (" • po zyskownej sprzedaży obserwacja trendu: dołek (spadek ≥ 20% od szczytu, odbicie ≥ 5%, kupno/sprzedaż ≥ 1,2, cena nadal powyżej "
                         "pierwszego wejścia) → ponowne wejście: 1/3 przy +10%, 1/3 przy +20%, reszta przy +30%, strata −15% albo 10 min; sekwencja "
                         "powtarzana do 5 razy w ciągu 60 min od pierwszego wejścia")
            return base + " • wyjście alarmowe przed zrzutem (T1/T2/T3) • ochrona kapitału jak w pozostałych wariantach"
        if k in PART_LIMITS:
            return (f"wejście: {ENTRIES[k[0]]} • wyjście: 1/3 przy +50%, 1/3 przy +100%, reszta przy +150%, najpóźniej po {PART_LIMITS[k] // 60} min "
                    f"• wyjście alarmowe przed zrzutem (T1/T2/T3) • kapitał {self.a.capital_sol:g} SOL, {self.guards()}")
        return (f"wejście: {ENTRIES[k[0]]} • wyjście: {EXITS[k[1]]}{f" (najpóźniej po {MICRO_LIMITS[k] // 60} min)" if k in MICRO_LIMITS else ""}{f", połowa przy +{MICRO_TP[k]:.0%}" if k in MICRO_TP else ""}{" • tylko monety spoza pump.fun (Meteora, Raydium…)" if k in NONPUMP_ONLY else ""} • {'BEZ wyjścia przed zrzutem (kontrola)' if k == 'BR0' else 'wyjście alarmowe przed zrzutem (T1/T2/T3)'} • kapitał {self.a.capital_sol:g} SOL, "
                f"{self.guards()} "
                f"• stawka ${self.a.stake:g} (pół Kelly dopiero po 200 transakcjach z istotnym zyskiem), wpływ na cenę ≤ {self.a.max_impact:.0%}")

    def save(self, now):
        st = {**self.st}
        self.state_path.with_suffix(".tmp").write_text(json.dumps(st), encoding="utf-8")
        os.replace(self.state_path.with_suffix(".tmp"), self.state_path)
        p = self.dir / f"{self.NAME}_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps(self.summary(now)), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)
        if not self.mem_ro:
            self.mem.prune(now)
            self.mem.save()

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
        for k in STRATS:
            self.st["strategies"][k] = {"open": [], "closed": [], "day": 0, "day_pnl": 0.0, "losses_row": 0, "pause_until": 0, "blocked": {},
                                        "dipwatch": {}, "key": k}
        self.fresh_cache = {}
        self.queue = []
        log(f"[{self.NAME}] wyniki wyczyszczone - poprzednie w {arch}")

    def step(self):
        now = self.clock()
        self.maybe_reset(now)
        if now - getattr(self, "seed_ts", 0) >= 3600 and not getattr(self.a, "no_blacklist", False):  # czarna lista z nagrywania
            self.seed_ts = now
            if self.mem_ro:
                self.mem = Memory(self.dir / "wallet_memory.json", SEED)
            n = self.mem.merge_seed(self.dir / "wallet_memory_seed_live.json")
            self.dumpers = top_dumpers([DETAILS, self.dir / "dump_wallets.json"])
            if n:
                log(f"[{self.NAME}] czarna lista: +{n} wpisow z nagranych danych")
        self.rpc_budget = self.a.rpc_budget_s  # wolny publiczny wezel (do 10 s na zapytanie) nie moze zatrzymac cyklu na minuty
        pf = getattr(self, "perf", None) or {"steps": 0, "slow": 0, "max_s": 0.0, "phase_max": {}, "missed": {"A": 0, "B": 0}, "since": int(now)}
        self.perf = pf
        t_all = time.time()
        for name, fn in (("lista", lambda: self.board(now)), ("wejścia", lambda: self.candidates(now)), ("kolejka", lambda: self.run_queue(now)),
                         ("pozycje", lambda: self.manage(now)), ("dołki", lambda: self.dips(now)),
                         ("wejścia2", lambda: self.candidates(self.clock())),  # drugi raz w cyklu: krotkie okno A (2-8 s) przy dluzszym cyklu
                         ("kolejka2", lambda: self.run_queue(self.clock()))):
            t = time.time()
            fn()
            pf["phase_max"][name] = round(max(pf["phase_max"].get(name, 0.0), time.time() - t), 2)
        dt = time.time() - t_all
        pf["steps"] += 1
        pf["slow"] += dt > 10  # cykl > 10 s - okno B (30-45 s) moze zostac przegapione
        pf["max_s"], pf["last_s"] = round(max(pf["max_s"], dt), 2), round(dt, 2)
        self.save(now)

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                log(f"blad cyklu bota V3: {type(e).__name__}: {e}")
            time.sleep(self.a.interval)


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="paper_trading")
    ap.add_argument("--name", default="v3sim", help="nazwa uslugi (pliki, zakladka)")
    ap.add_argument("--no-blacklist", action="store_true", help="bez odrzucania monet z czarnej listy (porownanie z glownym Botem V3)")
    ap.add_argument("--max-holder-share", type=float, default=0.0,
                    help="Bot V3-50: bez wejscia, gdy jeden portfel (nie pula) ma >= tyle podazy (0.5 = 50%%; 0 = bez sprawdzania)")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--feed-url", default=os.environ.get("CHAIN_FEED") or None,
                    help="tools/chain_feed.py - migracje na zywo (np. http://chainfeed:8096)")
    ap.add_argument("--rpc-budget-s", type=float, default=2.0, help="ile s na cykl wolno czekac na wezel Solany (sprawdzanie swiezych portfeli, T3)")
    ap.add_argument("--board-every", type=float, default=3.0)
    ap.add_argument("--max-age-s", type=float, default=660.0, help="sledzimy monety do tylu s po migracji (trzymane - dluzej)")
    ap.add_argument("--stake", type=float, default=5.0)
    ap.add_argument("--capital-sol", type=float, default=1.0)
    ap.add_argument("--daily-loss-frac", type=float, default=0.10)
    ap.add_argument("--max-open", type=int, default=5)
    ap.add_argument("--pause-s", type=float, default=1800.0)
    ap.add_argument("--max-impact", type=float, default=0.02)
    ap.add_argument("--min-roundtrip", type=float, default=0.90, help="natychmiastowa sprzedaz musi oddac tyle wydanego SOL")
    ap.add_argument("--latency-s", type=float, default=2.0, help="opoznienie wykonania (z napiwkiem Jito)")
    ap.add_argument("--fee-lamports", type=int, default=110000)
    ap.add_argument("--emergency-tip-lamports", type=int, default=1000000, help="sprzedaz alarmowa: wyzszy napiwek (0.001 SOL)")
    ap.add_argument("--quote-every-s", type=float, default=3.0)
    ap.add_argument("--rpc-url", default=os.environ.get("SOLANA_RPC") or "https://api.mainnet-beta.solana.com")
    ap.add_argument("--jup-url", default="https://lite-api.jup.ag/swap/v1")
    ap.add_argument("--jup-price-url", default="https://lite-api.jup.ag/price/v3")
    ap.add_argument("--slippage-bps", type=int, default=1000)
    ap.add_argument("--live", action="store_true", help=argparse.SUPPRESS)  # bot V3 tylko w symulacji
    ap.add_argument("--keypair", default="", help=argparse.SUPPRESS)
    return ap


def main():
    a = parser().parse_args()
    a.live = False
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log("start bota V3 (symulacja realna, bez transakcji)")
    V3Bot(d, a).run()


if __name__ == "__main__":
    main()
