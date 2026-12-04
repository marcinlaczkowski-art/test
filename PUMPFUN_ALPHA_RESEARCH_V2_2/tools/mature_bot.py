"""
Bot DOJRZAŁE (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji).

Pomysl: dojrzala moneta (>= 24 h, bez ryzyka szybkiego rugu twórcy) po okresie ciszy nagle rusza w gore - np. IMG 3.12 14:00-15:35 CET
(MC $72k -> $174k). Zrodlo: listy pump.fun Popularne (/coins/boards/trending) i Najwieksi gracze (/coins/boards/movers), wszystkie sieci.

Sygnal "wybicie po ciszy" (swiece 5 min, reguly ustalone przed startem z testu na 147 dojrzalych monetach z 3.12):
  * cisza: w 2 h przed ostatnimi 15 min (21 swiec) najwyzsza/najnizsza cena <= 1 + --quiet-range (15%),
  * wybicie: zamkniecie ostatniej swiecy >= najwyzsza cena z ciszy * (1 + --breakout) (+8%),
  * obrot ostatnich 15 min >= --vol-x (3) razy sredni obrot 15 min w ciszy i >= --min-vol-usd ($200),
  * ta sama moneta najwyzej raz na 2 h.
Wyjscia (rownolegle, osobne wyniki): w1 ruchomy cel od +10% (sprzedaz przy -15% od szczytu, nie nizej niz +10%), stop-loss -12%;
w2 ruchomy cel -20% od szczytu, stop-loss -15%. Obie: najpozniej po 3 h, koszt 2% na strone (cienkie pule, inne sieci).
Test historyczny (wynik po kosztach na transakcje): sr. +6%, mediana ok. 0%, bez 3 najlepszych +2%, losowe wejscia -3%;
najlepsze z 93 ustawien - mozliwe dopasowanie do szumu, dlatego tylko symulacja na nowych danych.

Wariant z trendem (usluga maturewave, --wave): swiece 1 min (15 s sa w cienkich pulach w ok. 80% puste).
  * wybicie po ciszy kupowane tylko, gdy trend 1 min rosnie (EMA 5 > EMA 20 i cena nie nizsza niz 5 min temu),
  * po wzmozonym ruchu (w ostatnich 2 h: 15 min z obrotem >= 3x sredni i >= $300, zakres ceny >= 40%) przy trendzie spadkowym
    moneta trafia na liste sledzonych (do 6 h, takze gdy zniknie z list pump.fun),
  * kolejna fala: cena zeszla >= 15% od szczytu ruchu, trend 1 min znow rosnie, zamkniecie >= 3% nad szczytem 15 min,
    obrot 5 min >= 2x sredni z ostatniej godziny i >= $100 -> kupno.
  Test (154 monety, swiece 1 min): kolejna fala dodatnia we wszystkich 8 ustawieniach (mediana +2,3%/transakcje), ale bez 3 najlepszych ok. 0.

Wariant "dolki" (usluga maturedip, --dip-entry): wybicie nie jest kupowane - moneta trafia na obserwowane (do --dip-watch-h, 3 h)
i bot kupuje dopiero na dolku wahniecia wg mapy ruchu (tools/swing.py, swiece 1 min, wahniecia >= 7%): spadek od ostatniego
szczytu >= 0,5 x typowy spadek, wyzsze dolki, odbicie >= 1%, cena nie przy szczycie fali. Test tej logiki (154 monety, 40 wejsc):
sr. +1,9%/transakcje (mediana -5%), stop-loss 35% (wejscie od razu na wybiciu: +8,2%, stop 20%) - wariant na zyczenie, do porownania na nowych danych.

  python tools/mature_bot.py --dir paper_trading
  python tools/mature_bot.py --dir paper_trading --wave --name maturewave
  python tools/mature_bot.py --dir paper_trading --dip-entry --name maturedip

Wariant "dolki na wszystkich" (usluga maturedip2, --dip-all): bez warunku wybicia po ciszy - kazda dojrzala moneta z list jest od razu
oceniana mapa ruchu; kupno, gdy dolek wahniecia (jak wyzej) i trend 1 min rosnie (EMA 5 > EMA 20). Powod: maturedip nie widzial monet
bez ciszy (np. QI 4.12: ciagle wahania 0,00083-0,00144, nigdy 2 h w zakresie 15%). Test na 60 monetach z list (5.12, swiece 1 min, ok. 20 h,
koszt 2%/strone): wynik po 4 h - mediana -2,7%, 47% zyskownych (losowe wejscia: -11,4%, 26%), ale bez 3 najlepszych -2,1% i tylko
32 wejscia - przewaga niepotwierdzona; wyjscia takie jak w maturedip, zeby porownac same wejscia.
  python tools/mature_bot.py --dir paper_trading --dip-all --name maturedip2 --peak-exit 0.15,0.05
"""
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, log, net_return  # noqa: E402
from tools.pop_bot import PopBot, board_coins, parser as pop_parser  # noqa: E402
from tools.swing import dip_entry, osc_signal, swing_map  # noqa: E402
from tools.trend import candles_to_bars  # noqa: E402

BOARDS = (("Popularne", f"{PF}/coins/boards/trending"), ("Najwięksi gracze", f"{PF}/coins/boards/movers"))
MATURE_STRATEGIES = {
    # od 4.12: bez stop-lossa i bez limitu 3 h - trzymanie do tygodnia, potem decyzja uzytkownika na stronie (trzymaj +7 dni / zamknij)
    "w1": {"name": "ruchomy cel −15% od szczytu, bez stop-lossa, tydzień + decyzja", "trail": 0.15, "reentry": False},
    "w2": {"name": "ruchomy cel −20% od szczytu, bez stop-lossa, tydzień + decyzja", "trail": 0.20, "reentry": False},
    # bot DOJRZAŁE — falowanie (--osc): cele i wyjscie dolem z planu sygnalu (osc_exits), limit czasu z --max-hold-h
    "o1": {"name": "falowanie: cel +0,6× typowego wzrostu, wyjście 7% pod zakresem, najpóźniej 2 h", "trail": 0, "reentry": False},
    "o2": {"name": "falowanie: cel 75% zakresu 3 h, wyjście 7% pod zakresem, najpóźniej 2 h", "trail": 0, "reentry": False},
}
DEX = "https://api.dexscreener.com/latest/dex/tokens/"  # plynnosc pul (wszystkie sieci, bez klucza, limit 300/min)
DECISIONS = "{}_DECISIONS.jsonl"  # zlecenia ze strony (tools/live_config_server.py): {"strategy", "mint", "entry_ts", "action": hold|close}
LOOK, RECENT = 24, 3
DEAD_LIQ = 100.0  # pula ponizej tylu USD - pozycji nie da sie sprzedac (wynik -100%)  # 2 h swiec 5 min; ostatnie 15 min = wybicie


def breakout(bars, quiet_range=0.15, brk=0.08, vol_x=3.0, min_vol=200.0):
    """Slupki (o, h, l, c, vol) -> None (brak sygnalu) albo opis wybicia po ciszy."""
    if not bars or len(bars) < LOOK:
        return None
    prev, now = bars[-LOOK:-RECENT], bars[-RECENT:]
    hi, lo = max(b[1] for b in prev), min(b[2] for b in prev)
    if lo <= 0 or hi / lo > 1 + quiet_range:
        return None
    if now[-1][3] < hi * (1 + brk):
        return None
    avg = sum(b[4] for b in prev) / len(prev) * RECENT
    vol = sum(b[4] for b in now)
    if vol < vol_x * max(avg, 1.0) or vol < min_vol:
        return None
    return {"quiet": hi / lo - 1, "up": now[-1][3] / hi - 1, "vol": vol, "vol_x": vol / max(avg, 1.0)}


def ema(xs, n):
    k, e, out = 2 / (n + 1), xs[0], []
    for x in xs:
        e += k * (x - e)
        out.append(e)
    return out


def trend_up(m1):
    """Trend 1 min rosnie: EMA 5 > EMA 20 i ostatnie zamkniecie nie nizsze niz 5 min wczesniej."""
    if not m1 or len(m1) < 25:
        return False
    c = [b[3] for b in m1]
    return ema(c, 5)[-1] > ema(c, 20)[-1] and c[-1] >= c[-6]


def surge(m1, x=3.0, min_vol=300.0, rng=0.40):
    """Wzmozony ruch w ostatnich 2 h (swiece 1 min): szczyt ceny albo None."""
    if not m1 or len(m1) < 120:
        return None
    w = m1[-120:]
    avg = sum(b[4] for b in w) / 8
    best = max(sum(b[4] for b in w[j:j + 15]) for j in range(0, 106, 5))
    hi, lo = max(b[1] for b in w), min(b[2] for b in w)
    if best >= x * max(avg, 1.0) and best >= min_vol and lo > 0 and hi / lo - 1 >= rng:
        return hi
    return None


def next_wave(m1, peak, pull=0.15, brk=0.03, vol_x=2.0, min_vol=100.0):
    """Kolejna fala po spadku: opis albo None."""
    if not m1 or len(m1) < 61 or not trend_up(m1):
        return None
    low15 = min(b[2] for b in m1[-15:])
    hi15 = max(b[1] for b in m1[-16:-1])
    v5 = sum(b[4] for b in m1[-5:])
    vavg = sum(b[4] for b in m1[-60:-5]) / 55 * 5
    if low15 > peak * (1 - pull) or m1[-1][3] < hi15 * (1 + brk) or v5 < vol_x * max(vavg, 1.0) or v5 < min_vol:
        return None
    return {"from_peak": low15 / peak - 1, "up": m1[-1][3] / hi15 - 1, "vol": v5}


class MatureBot(PopBot):
    NAME = "maturebot"
    STRATS = MATURE_STRATEGIES

    def __init__(self, d, a, get=None, alerts=None):
        super().__init__(d, a, get, alerts)
        self.TITLE = "Bot DOJRZAŁE — wybicie po ciszy"
        self.ENTRY_RULE = (f"moneta z list Popularne / Największe ruchy starsza niż {a.min_age_h:g} h, MC ≥ ${a.min_mc / 1000:g}k; "
                           f"cisza: w 2 h przed ostatnimi 15 min cena w zakresie ≤ {a.quiet_range:.0%}; wybicie: zamknięcie ≥ {a.breakout:.0%} "
                           f"powyżej szczytu ciszy, obrót 15 min ≥ {a.vol_x:g}× średni i ≥ ${a.min_vol_usd:g}; ta sama moneta najwyżej raz na 2 h; "
                           f"bez stop-lossa; po {a.decide_after_h / 24:g} dniach decyzja na stronie: trzymaj (+{a.decide_after_h / 24:g} dni) albo zamknij; koszt {a.cost:.0%}/stronę")
        self.st["board"].setdefault("last_sig", {})
        self.st["board"].setdefault("waves", {})  # mint -> {chain, symbol, ts, peak}: sledzone po wzmozonym ruchu
        self.m1_cache = {}
        self.st["board"].setdefault("dips", {})  # mint -> {chain, symbol, ts, reason}: obserwowane po wybiciu (wariant dolki)
        self.maps = []
        self.liq_cache = {}  # mint -> (czas, plynnosc USD albo None)
        if a.min_liq_usd or a.exit_liq_usd:
            self.ENTRY_RULE += (f"; PŁYNNOŚĆ (DexScreener / pump.fun): kupno tylko przy puli ≥ ${a.min_liq_usd / 1000:g}k; otwarta pozycja zamykana, "
                                f"gdy pula spadnie poniżej ${a.exit_liq_usd / 1000:g}k (poniżej ${DEAD_LIQ:g} — wynik −100%, nie da się sprzedać)")
        if a.peak_exit:
            d_, f_ = (float(x) for x in a.peak_exit.split(","))
            self.ENTRY_RULE += f"; dodatkowe wyjście: spadek −{d_:.0%} od szczytu, gdy wynik po kosztach ≥ +{f_:.0%}"
        if a.dip_entry:
            self.TITLE = "Bot DOJRZAŁE — dołki (mapa ruchu)"
            self.ENTRY_RULE += (f"; DOŁKI: wybicie nie jest kupowane — moneta trafia na obserwowane do {a.dip_watch_h:g} h; kupno dopiero na dołku "
                                f"wahnięcia wg mapy ruchu (świece 1 min, wahnięcia ≥ {a.swing_th:.0%}): spadek od ostatniego szczytu ≥ "
                                f"{a.dip_r:.0%} typowego spadku, wyższe dołki, odbicie ≥ {a.dip_bounce:.0%}, cena nie przy szczycie fali")
        if a.dip_all:
            self.TITLE = "Bot DOJRZAŁE — dołki na wszystkich monetach"
            self.ENTRY_RULE = (f"moneta z list Popularne / Największe ruchy starsza niż {a.min_age_h:g} h, MC ≥ ${a.min_mc / 1000:g}k — BEZ warunku ciszy i wybicia; "
                               f"kupno na dołku wahnięcia wg mapy ruchu (świece 1 min, wahnięcia ≥ {a.swing_th:.0%}): spadek od ostatniego szczytu ≥ "
                               f"{a.dip_r:.0%} typowego spadku, wyższe dołki, odbicie ≥ {a.dip_bounce:.0%}, cena nie przy szczycie fali, trend 1 min rosnący "
                               f"(EMA 5 > EMA 20); ta sama moneta najwyżej raz na 2 h; bez stop-lossa; po {a.decide_after_h / 24:g} dniach decyzja na stronie; "
                               f"koszt {a.cost:.0%}/stronę" + (self.ENTRY_RULE.split("; dodatkowe wyjście")[1:] and "; dodatkowe wyjście" + self.ENTRY_RULE.split("; dodatkowe wyjście")[1] or ""))
        self.osc_plan = self.st["board"].setdefault("osc_plan", {})  # mint -> plan sygnalu falowania (cele, wyjscie dolem)
        if a.osc:
            self.TITLE = "Bot DOJRZAŁE — falowanie"
            self.ENTRY_RULE = (f"moneta z list Popularne / Największe ruchy starsza niż {a.min_age_h:g} h, MC ≥ ${a.min_mc / 1000:g}k, płynność ≥ ${a.min_liq_usd / 1000:g}k; "
                               "FALOWANIE (świece 1 min, ostatnie 3 h): ≥ 6 wahnięć ≥ 7%, typowy wzrost ≥ 12%; kupno w dolnej ćwierci zakresu 3 h po odbiciu ≥ 2% "
                               "od dołka 5 min; o1 — cel +0,6× typowego wzrostu, o2 — cel 75% zakresu; obie: sprzedaż 7% pod dołkiem zakresu "
                               f"(zakres pękł) albo najpóźniej po {a.max_hold_h:g} h; koszt {a.cost:.0%}/stronę; ta sama moneta najwyżej raz na 2 h")
        if a.wave:
            self.TITLE = "Bot DOJRZAŁE — fale (trend 1 min)"
            self.ENTRY_RULE += ("; TREND: wybicie tylko przy rosnącym trendzie 1 min (EMA 5 > EMA 20); po wzmożonym ruchu (zakres ≥ 40%, obrót 15 min "
                                "≥ 3× średni) przy trendzie spadkowym moneta jest śledzona do 6 h, kupno w kolejnej fali: spadek ≥ 15% od szczytu, "
                                "trend 1 min znów rośnie, zamknięcie ≥ 3% nad szczytem 15 min, obrót 5 min ≥ 2× średni i ≥ $100")

    def maybe_reset(self):
        """Plik {name}_RESET (przycisk na stronie / diag reset): wyniki do archiwum/, start od zera (tylko papier)."""
        f = self.dir / f"{self.NAME}_RESET"
        if not f.exists():
            return
        f.unlink()
        arch = self.dir / "archive" / f"{self.NAME}-{time.strftime('%Y%m%d-%H%M%S')}"
        arch.mkdir(parents=True, exist_ok=True)
        for q in (self.state_path, self.dir / f"{self.NAME}_summary.json"):
            if q.exists():
                shutil.copy2(q, arch / q.name)
        for st in self.st["strategies"].values():
            st.update(open=[], closed=[], first_entry={}, pending={}, skipped=0)
        for k in ("last_sig", "waves", "dips", "osc_plan"):
            self.st["board"][k] = {}
        self.osc_plan = self.st["board"]["osc_plan"]
        self.st["started"] = int(time.time())
        log(f"[{self.NAME}] wyniki wyczyszczone - poprzednie w {arch}")

    def step(self):
        self.maybe_reset()
        self.decisions()
        super().step()
        self.osc_exits()
        self.liq_exits()
        self.peak_exits()
        self.mark_decide()
        self.save()

    def liquidity(self, mint, ref_price=None, max_age=None):
        """Plynnosc USD najwiekszej puli monety wg DexScreener (moneta jako baseToken, cena w granicach x2 od ref_price); None = brak danych."""
        now = time.time()
        hit = self.liq_cache.get(mint)
        if hit and now - hit[0] < (self.a.liq_check_s if max_age is None else max_age):
            return hit[1]
        j = self.get(DEX + mint)
        if not isinstance(j, dict):
            return hit[1] if hit else None  # blad zapytania - poprzednia wartosc
        liq = 0.0
        for x in j.get("pairs") or []:
            try:
                px, lq = float(x.get("priceUsd") or 0), float((x.get("liquidity") or {}).get("usd") or 0)
            except (TypeError, ValueError):
                continue
            if ((x.get("baseToken") or {}).get("address") or "").lower() != mint.lower():
                continue  # para, w ktorej moneta jest druga strona (cena i plynnosc innej monety)
            if ref_price and px and not (0.5 <= px / ref_price <= 2.0):
                continue  # inna moneta / pula z inna cena
            liq = max(liq, lq)
        self.liq_cache[mint] = (now, liq)
        if len(self.liq_cache) > 2000:
            self.liq_cache = {k: v for k, v in self.liq_cache.items() if now - v[0] < 3600}
        return liq

    def liq_ok(self, c_liq, mint):
        """Kupno: plynnosc z listy pump.fun (gdy jest), inaczej DexScreener. (ok, opis)."""
        if not self.a.min_liq_usd:
            return True, None
        liq = c_liq if c_liq is not None else self.liquidity(mint, max_age=300)
        if liq is None:
            return True, None  # brak danych - nie blokujemy
        if liq < self.a.min_liq_usd:
            return False, f"płynność ${liq / 1000:.1f}k < ${self.a.min_liq_usd / 1000:g}k"
        return True, liq

    def osc_exits(self):
        """--osc: cel (o1/o2) i wyjscie dolem z planu sygnalu; limit czasu - w update_positions (max_hold_h)."""
        if not self.a.osc:
            return
        held = set()
        for s in self.strats:
            for p in list(s.st["open"]):
                held.add(p["mint"])
                plan = self.osc_plan.get(p["mint"])
                if "osc" not in p and plan:
                    p["osc"] = {"tp": plan["tp1"] if s.key == "o1" else plan["tp2"], "stop": plan["stop"]}
                o, last = p.get("osc"), p.get("last")
                if not o or not last:
                    continue
                if not hasattr(s, "just_closed"):
                    s.just_closed = set()
                if last >= o["tp"]:
                    s.close(p, last, "cel falowania")
                elif last <= o["stop"]:
                    s.close(p, last, "zakres pękł (7% pod dołkiem 3 h)")
        for m in [m for m, v in self.osc_plan.items() if m not in held and time.time() - v.get("ts", 0) > 3 * 3600]:
            del self.osc_plan[m]

    def liq_exits(self):
        """Otwarte pozycje: co --liq-check-s s plynnosc puli; ponizej --exit-liq-usd - zamkniecie (ponizej DEAD_LIQ wynik -100%)."""
        if not self.a.exit_liq_usd:
            return
        for s in self.strats:
            for p in list(s.st["open"]):
                liq = self.liquidity(p["mint"], p.get("last"))
                if liq is None:
                    continue
                p["liq"] = round(liq)
                if liq >= self.a.exit_liq_usd:
                    continue
                if not hasattr(s, "just_closed"):
                    s.just_closed = set()
                price = p.get("last") or p["entry"]
                if liq < DEAD_LIQ:
                    price = p["entry"] * 1e-9
                s.close(p, price, f"brak płynności: pula ${liq:,.0f}".replace(",", " "))

    def peak_exits(self):
        """--peak-exit: sprzedaz po spadku o DROP od szczytu, jesli wynik (po kosztach) jest nadal >= FLOOR (np. 0.15,0.05)."""
        if not self.a.peak_exit:
            return
        drop, floor = (float(x) for x in self.a.peak_exit.split(","))
        for s in self.strats:
            for p in list(s.st["open"]):
                last, peak = p.get("last"), p.get("max")
                if not last or not peak or last > peak * (1 - drop):
                    continue
                r = net_return(p["entry"], last, self.a.cost)
                if r >= floor:
                    if not hasattr(s, "just_closed"):
                        s.just_closed = set()
                    s.close(p, last, f"−{drop:.0%} od szczytu przy wyniku {r:+.0%}")

    def mark_decide(self):
        now = time.time()
        for s in self.strats:
            for p in s.st["open"]:
                hu = p.setdefault("hold_until", int(p["entry_ts"] + self.a.decide_after_h * 3600))
                p["decide"] = now >= hu

    def decisions(self):
        """Zlecenia ze strony + oznaczenie pozycji po tygodniu (p['decide'] = czeka na decyzje; bez decyzji pozycja trwa)."""
        now = time.time()
        fp = Path(self.a.dir) / DECISIONS.format(self.NAME)
        rows = []
        if fp.exists():
            tmp = fp.with_suffix(".work")
            try:
                os.replace(fp, tmp)
                rows = [json.loads(x) for x in tmp.read_text(encoding="utf-8").splitlines() if x.strip()]
                tmp.unlink()
            except (OSError, ValueError):
                rows = []
        by = {s.key: s for s in self.strats}
        for r in rows:
            s = by.get(r.get("strategy"))
            p = next((p for p in (s.st["open"] if s else []) if p["mint"] == r.get("mint") and p["entry_ts"] == r.get("entry_ts")), None)
            if not p:
                continue
            if r.get("action") == "close":
                price, _ = self.price(p["chain"], p["mint"])
                if not hasattr(s, "just_closed"):
                    s.just_closed = set()
                s.close(p, price or p["last"], "zamknięta decyzją na stronie")
            elif r.get("action") == "hold":
                p["hold_until"] = int(max(p.get("hold_until") or 0, now) + self.a.decide_after_h * 3600)
                p["decide"] = False
                log(f"[{s.key}] {p.get('symbol') or p['mint'][:8]}: trzymam dalej do {time.strftime('%d.%m %H:%M', time.gmtime(p['hold_until']))} UTC")
        self.mark_decide()

    def m1(self, chain, mint):
        """Swiece 1 min (ostatnie ok. 3 h) - pamiec 30 s."""
        now = time.time()
        hit = self.m1_cache.get(mint)
        if hit and now - hit[0] < 30:
            return hit[1]
        j = self.get(f"{PF}/candles/{chain}/{mint}?res=1m&to={int(now * 1000)}&limit=200")
        cs = (j or {}).get("candles") if isinstance(j, dict) else None
        bars = None
        if cs:
            try:
                bars = candles_to_bars(cs, 60)
            except (KeyError, TypeError, ValueError):
                bars = None
        self.m1_cache[mint] = (now, bars)
        if len(self.m1_cache) > 400:
            self.m1_cache = {k: v for k, v in self.m1_cache.items() if now - v[0] < 300}
        return bars

    def new_signals(self):
        now = time.time()
        if now < self.next_board:
            return []
        self.next_board = now + self.a.board_every
        coins = {}
        for name, url in BOARDS:
            for rank, c in board_coins(self.get(f"{url}?limit={self.a.top}"), self.a.top):
                coins.setdefault((c["chain_id"], c["mint"]), (name, rank, c))
        last = self.st["board"]["last_sig"]
        if not coins:
            log("listy puste albo niedostepne - tylko sledzone monety")
            return (self.wave_entries(self.st["board"]["waves"], last, now, set()) if self.a.wave else []) + (self.dip_entries(now) if self.a.dip_entry else [])
        self.st["board"]["ts"] = int(now)
        for k in [k for k, v in last.items() if now - v > 48 * 3600]:
            del last[k]
        out, watch = [], []
        waves = self.st["board"]["waves"]
        if self.a.dip_all:
            self.maps = []
        for (ch, m), (name, rank, c) in coins.items():
            age_h = (now - (c.get("created_timestamp") or now * 1000) / 1000) / 3600
            mc = c.get("usd_market_cap") or 0
            if age_h < self.a.min_age_h or mc < self.a.min_mc:
                continue
            why = []
            if now - last.get(m, 0) < 2 * 3600:
                why.append("sygnał w ostatnich 2 h")
            if not why:
                ok_l, lw = self.liq_ok(c.get("canonical_pool_liquidity_usd"), m)
                if not ok_l:
                    why.append(lw)
            sig = None
            if self.a.osc:  # falowanie: bez wybicia, sygnal z mapy wahniec 1 min
                plan = None
                if not why:
                    plan, owhy = osc_signal(self.m1(ch, m))
                    if not plan:
                        why.append(owhy)
            elif self.a.dip_all:  # bez wybicia: od razu mapa ruchu i dolek wahniecia przy rosnacym trendzie 1 min
                dwhy = None
                if not why:
                    m1 = self.m1(ch, m)
                    mp = swing_map(m1, self.a.swing_th)
                    ok, dwhy = dip_entry(mp, self.a.dip_r, self.a.dip_bounce)
                    if ok and not trend_up(m1):
                        ok, dwhy = False, "dołek, ale trend 1 min spadkowy — czekam"
                    if mp:
                        self.maps.append({"mint": m, "chain": ch, "symbol": (c.get("symbol") or "").strip() or None, "since": int(now),
                                          "signal": f"{name} #{rank}", "map": mp, "buy": ok, "why": dwhy})
                    if not ok:
                        why.append(dwhy)
            else:
                sig = None if why else breakout(self.bars(ch, m), self.a.quiet_range, self.a.breakout, self.a.vol_x, self.a.min_vol_usd)
            if not why and not sig and not self.a.dip_all and not self.a.osc:
                why.append("brak wybicia po ciszy")
            if self.a.wave and not why:
                m1 = self.m1(ch, m)
                if not trend_up(m1):
                    why.append("wybicie, ale trend 1 min spadkowy")
            if self.a.wave and why and m not in waves and now - last.get(m, 0) >= 2 * 3600:
                m1 = self.m1(ch, m)
                pk = surge(m1)
                if pk and not trend_up(m1):
                    waves[m] = {"chain": ch, "symbol": (c.get("symbol") or "").strip() or None, "ts": int(now), "peak": pk}
                    why.append("wzmożony ruch, trend spadkowy — śledzę, kupno w kolejnej fali")
            sym = (c.get("symbol") or "").strip() or None
            watch.append({"rank": rank, "mint": m, "chain": ch, "symbol": sym, "age_h": round(age_h, 1), "mc": mc,
                          "vol_1h": c.get("volume_1h_usd"), "holders": c.get("holder_count"), "list": name,
                          "signal": sig, "rise_1h": sig and sig["up"], "buy": not why, "why_not": why})
            if not why and self.a.dip_entry:
                last[m] = int(now)
                self.st["board"]["dips"][m] = {"chain": ch, "symbol": sym, "ts": int(now),
                                               "reason": f"wybicie +{sig['up']:.0%} po ciszy {sig['quiet']:.0%}"}
                watch[-1].update(buy=False, why_not=["wybicie — obserwuję, kupno na dołku wahnięcia"])
                continue
            if not why and self.a.osc:
                last[m] = int(now)
                self.osc_plan[m] = {**plan, "ts": int(now)}
                out.append({"mint": m, "chain": ch, "symbol": sym, "reason": f"{name} #{rank}, {age_h / 24:.1f} dnia, MC ${mc / 1000:.0f}k: {owhy}"})
                continue
            if not why and self.a.dip_all:
                last[m] = int(now)
                out.append({"mint": m, "chain": ch, "symbol": sym, "reason": f"{name} #{rank}, {age_h / 24:.1f} dnia, MC ${mc / 1000:.0f}k: {dwhy}"})
                continue
            if not why:
                last[m] = int(now)
                out.append({"mint": m, "chain": ch, "symbol": sym,
                            "reason": f"{name} #{rank}, {age_h / 24:.1f} dnia, MC ${mc / 1000:.0f}k: cisza {sig['quiet']:.0%}, "
                                      f"wybicie +{sig['up']:.0%}, obrót 15 min ${sig['vol']:.0f} ({sig['vol_x']:.1f}×)"})
        if self.a.wave:
            out += self.wave_entries(waves, last, now, {o["mint"] for o in out})
        if self.a.dip_entry:
            out += self.dip_entries(now)
        self.watch = sorted(watch, key=lambda w: (not w["buy"], w["rank"]))[:60]
        return out

    def wave_entries(self, waves, last, now, taken):
        """Sledzone monety: kupno w kolejnej fali; sledzenie konczy sie po 6 h albo po kupnie."""
        out = []
        for m, w in list(waves.items()):
            if now - w["ts"] > self.a.wave_watch_h * 3600:
                del waves[m]
                continue
            if m in taken:
                continue
            m1 = self.m1(w["chain"], m)
            if not m1:
                continue
            w["peak"] = max(w["peak"], max(b[1] for b in m1[-5:]))
            nw = next_wave(m1, w["peak"])
            if nw:
                del waves[m]
                last[m] = int(now)
                out.append({"mint": m, "chain": w["chain"], "symbol": w["symbol"],
                            "reason": f"kolejna fala: {nw['from_peak']:.0%} od szczytu ruchu, wybicie +{nw['up']:.0%} nad 15 min, obrót 5 min ${nw['vol']:.0f}"})
        return out

    def dip_entries(self, now):
        """Obserwowane po wybiciu: mapa ruchu (swiece 1 min) i kupno na dolku wahniecia; obserwacja konczy sie po kupnie albo czasie."""
        out, maps = [], []
        dips = self.st["board"]["dips"]
        for m, w in list(dips.items()):
            if now - w["ts"] > self.a.dip_watch_h * 3600:
                del dips[m]
                continue
            mp = swing_map(self.m1(w["chain"], m), self.a.swing_th)
            ok, why = dip_entry(mp, self.a.dip_r, self.a.dip_bounce)
            maps.append({"mint": m, "chain": w["chain"], "symbol": w["symbol"], "since": w["ts"], "signal": w["reason"],
                         "map": mp, "buy": ok, "why": why})
            if ok:
                ok_l, lw = self.liq_ok(None, m)
                if not ok_l:
                    maps[-1].update(buy=False, why=lw)
                    continue
                del dips[m]
                out.append({"mint": m, "chain": w["chain"], "symbol": w["symbol"], "reason": f"{why} (po: {w['reason']})"})
        self.maps = maps
        return out

    def extra_summary(self):
        return {**super().extra_summary(), "waves": [{"mint": m, **w} for m, w in self.st["board"]["waves"].items()], "swing_map": self.maps}


def parser():
    ap = pop_parser()
    ap.set_defaults(strategies="w1,w2", max_hold_h=0.0, max_open=300, api_price_every=60.0, name="maturebot", cost=0.02, take_profit=0.10, board_every=120.0, top=100,
                    min_mc=20000.0)
    ap.add_argument("--min-age-h", type=float, default=24.0, help="tylko monety starsze niz tyle godzin")
    ap.add_argument("--quiet-range", type=float, default=0.15, help="maks. zakres ceny w ciszy (2 h)")
    ap.add_argument("--breakout", type=float, default=0.08, help="zamkniecie co najmniej tyle powyzej szczytu ciszy")
    ap.add_argument("--vol-x", type=float, default=3.0, help="obrot ostatnich 15 min wzgledem sredniego w ciszy")
    ap.add_argument("--min-vol-usd", type=float, default=200.0, help="min. obrot ostatnich 15 min (USD)")
    ap.add_argument("--peak-exit", default="", help="DROP,FLOOR: sprzedaz po spadku o DROP od szczytu przy wyniku >= FLOOR (np. 0.15,0.05)")
    ap.add_argument("--decide-after-h", type=float, default=168.0, help="po tylu godzinach pozycja czeka na decyzje (trzymaj / zamknij)")
    ap.add_argument("--wave", action="store_true", help="trend 1 min: bez wejsc przy spadku, sledzenie i kupno w kolejnej fali")
    ap.add_argument("--wave-watch-h", type=float, default=6.0, help="jak dlugo sledzimy monete po wzmozonym ruchu")
    ap.add_argument("--dip-entry", action="store_true", help="wybicie -> obserwowane, kupno na dolku wahniecia wg mapy ruchu")
    ap.add_argument("--min-liq-usd", type=float, default=0.0, help="kupno tylko przy plynnosci puli >= tyle USD (0 = bez)")
    ap.add_argument("--exit-liq-usd", type=float, default=0.0, help="zamkniecie pozycji, gdy plynnosc puli spadnie ponizej tyle USD (0 = bez)")
    ap.add_argument("--liq-check-s", type=float, default=300.0, help="co ile s sprawdzamy plynnosc otwartych pozycji")
    ap.add_argument("--osc", action="store_true", help="falowanie: kupno w dolnej czesci zakresu 3 h monet stale falujacych (strategie o1,o2)")
    ap.add_argument("--dip-all", action="store_true", help="bez wybicia: kazda dojrzala moneta z list oceniana mapa ruchu, kupno na dolku przy trendzie 1 min w gore")
    ap.add_argument("--dip-watch-h", type=float, default=3.0, help="jak dlugo obserwujemy monete po wybiciu")
    ap.add_argument("--swing-th", type=float, default=0.07, help="minimalne wahniecie (zygzak) w mapie ruchu")
    ap.add_argument("--dip-r", type=float, default=0.5, help="spadek od szczytu jako czesc typowego spadku")
    ap.add_argument("--dip-bounce", type=float, default=0.01, help="minimalne odbicie od dolka")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota {a.name} (PAPIER): dojrzale monety >= {a.min_age_h:g} h, wybicie po ciszy, strategie {a.strategies}")
    MatureBot(d, a).run()


if __name__ == "__main__":
    main()
