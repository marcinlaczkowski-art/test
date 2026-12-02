"""
Bot POPULARNE (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji).

Zrodlo: lista "Popularne" na pump.fun (frontend-api-v3 /coins/boards/trending, wszystkie sieci), czytana co --board-every s.
Kupno, gdy moneta z listy spelnia WSZYSTKIE warunki (sprawdzane przy kazdym odczycie, bez karencji):
  * mloda: utworzona mniej niz --max-age-h (12 h) temu - takie tokeny czesto zyja krotko,
  * parametry inwestycji: MC >= --min-mc, obrot 1 h >= --min-vol-1h, plynnosc puli >= --min-liq (gdy znana),
    posiadacze >= --min-holders, top 10 portfeli <= --max-top10 (gdy znane), werdykt bezpieczenstwa pump.fun = allow,
  * szybka: w ostatniej godzinie (12 swiec 5 min) cena przeszla zakres >= --min-range-1h (najwyzsza/najnizsza)
    i obrot byl w >= --min-active-bars swiecach - bot ma tradowac szybko, nie trzymac wolnych monet,
  * trend ROSNĄCY i nie przegrzany (tools/trend.py, swiece 5 min z pump.fun v3).
Po sprzedazy ta sama moneta jest kupowana ponownie przy kolejnym odczycie, jesli nadal spelnia warunki (trend rosnie).
Krotkie trzymanie: pozycja jest sprzedawana najpozniej po --max-hold-h (domyslnie 2 h), takze ze strata.
Wariant szybki (usluga popfast): --name popfast --res 1m --interval 5 - trend ze swiec 1 min (okna 4 i 12 min),
cena otwartych pozycji co 5 s z API; osobne pliki popfast_*.
Kopia ze strumieniem (usluga popstream): jak popfast, ale --interval 1 --use-stream --api-price-every 5 - ceny monet Solana
co ~1 s ze strumienia (tools/price_stream.py), inne sieci z API co 5 s; osobne pliki popstream_*.
Strategie wyjscia (rownolegle, osobne wyniki): v0 sprzedaz przy +10% po kosztach, v3 ruchomy cel
(po +10% sprzedaz przy -10% od szczytu, nie nizej niz +10%).

  python tools/pop_bot.py --dir paper_trading
"""
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, HoldBot, log, parser as hold_parser  # noqa: E402
from tools.trend import MIN_BARS, activity, is_rising, trend_features  # noqa: E402

BOARD = f"{PF}/coins/boards/trending"
POP_STRATEGIES = {
    "v0": {"name": "sprzedaż przy +10%", "trail": 0.0, "reentry": False},
    "v3": {"name": "ruchomy cel", "trail": 0.10, "reentry": False},
    # z potwierdzeniem wejscia (bot popsafe): kupno dopiero, gdy po 2 min cena nie jest nizsza niz przy sygnale
    "c0": {"name": "+10% po potwierdzeniu", "trail": 0.0, "reentry": False, "confirm_s": 120},
    "c3": {"name": "ruchomy cel po potwierdzeniu", "trail": 0.10, "reentry": False, "confirm_s": 120},
    # z wymuszona sprzedaza przy spadku ceny o 30% od wejscia (bot popstop)
    "s0": {"name": "+10% ze stop-lossem −30%", "trail": 0.0, "reentry": False, "stop": 0.30},
    "s3": {"name": "ruchomy cel ze stop-lossem −30%", "trail": 0.10, "reentry": False, "stop": 0.30},
    # czesciowa realizacja zyskow (boty poppart, gradpart): 1/3 przy +50%, 1/3 przy +100%, reszta przy +150% (po kosztach)
    "p0": {"name": "częściowo +50/+100/+150%", "trail": 0.0, "reentry": False, "partials": [[0.5, 1 / 3], [1.0, 1 / 3], [1.5, 1 / 3]]},
    "p1": {"name": "częściowo +50/+100/+150%, reszta chroniona na +10%", "trail": 0.0, "reentry": False,
           "partials": [[0.5, 1 / 3], [1.0, 1 / 3], [1.5, 1 / 3]], "protect": 0.10},
}


def board_coins(j, top):
    """Odpowiedz listy -> [(pozycja, moneta)] dla pierwszych `top`."""
    coins = (j or {}).get("coins") if isinstance(j, dict) else None
    return [(i + 1, c) for i, c in enumerate((coins or [])[:top]) if c.get("mint") and c.get("chain_id")]


def basic_check(c, a, now):
    """Wiek i parametry inwestycji (bez trendu). Zwraca (wiek_h, lista powodow odrzucenia)."""
    age_h = (now - (c.get("created_timestamp") or 0) / 1000) / 3600
    why = []
    if age_h >= a.max_age_h:
        why.append(f"starsza niż {a.max_age_h:g} h")
    if age_h < getattr(a, "min_age_h", 0):
        why.append(f"młodsza niż {a.min_age_h:g} h (wariant tylko dla starych monet)")
    mc, vol = c.get("usd_market_cap") or 0, c.get("volume_1h_usd") or 0
    liq, holders, top10 = c.get("canonical_pool_liquidity_usd"), c.get("holder_count"), c.get("top10_share_bps")
    if mc < a.min_mc:
        why.append(f"MC ${mc / 1000:.0f}k")
    if vol < a.min_vol_1h:
        why.append(f"obrót 1 h ${vol / 1000:.1f}k")
    if liq is not None and liq < a.min_liq:
        why.append(f"płynność ${liq / 1000:.1f}k")
    if holders is not None and holders < a.min_holders:
        why.append(f"{holders} posiadaczy")
    if top10 is not None and top10 / 10000 > a.max_top10:
        why.append(f"top 10 portfeli {top10 / 100:.0f}%")
    verdict = (c.get("security_verdict") or {}).get("verdict")
    if verdict and verdict != "allow":
        why.append(f"bezpieczeństwo: {verdict}")
    return age_h, why


class PopBot(HoldBot):
    NAME = "popbot"
    TITLE = "Bot POPULARNE"
    STRATS = POP_STRATEGIES
    BOARD_URL = BOARD  # lista monet - inne boty (np. moverbot) podmieniaja ja na inna zakladke pump.fun
    LIST_NAME = "Popularne"

    def __init__(self, d, a, get=None, alerts=None):
        super().__init__(d, a, get, alerts)
        mins = self.slot / 60
        self.TITLE = "Bot POPULARNE" + ("" if self.res == "5m" else f" — szybki (świece {self.res}, cena co {a.interval:g} s)")
        self.win_short, self.win_long = f"{4 * mins:g} min", f"{12 * mins:g} min"
        self.act_n = 3600 // self.slot  # filtr ruchu ceny zawsze z ostatniej godziny
        self.act_min = math.ceil(a.min_active_bars / 12 * self.act_n)
        self.ENTRY_RULE = (f"moneta z listy {self.LIST_NAME} młodsza niż {a.max_age_h:g} h, MC ≥ ${a.min_mc / 1000:g}k, obrót 1 h ≥ ${a.min_vol_1h / 1000:g}k, "
                           f"płynność ≥ ${a.min_liq / 1000:g}k, ≥ {a.min_holders} posiadaczy, top 10 ≤ {a.max_top10:.0%}, "
                           f"szybka (zakres ceny w 1 h ≥ {a.min_range_1h:.0%}, obrót w ≥ {self.act_min}/{self.act_n} świecach {self.res}), "
                           f"trend ROSNĄCY (świece {self.res}, okna {self.win_short} i {self.win_long}); sprzedaż najpóźniej po {a.max_hold_h:g} h; po sprzedaży kupuje ponownie, jeśli trend dalej rośnie")
        self.st.setdefault("board", {"ts": 0})
        self.st["board"].setdefault("first_seen", {})  # mint -> kiedy bot pierwszy raz zobaczyl monete na liscie
        self.next_board = 0.0
        self.watch = []

    def new_signals(self):
        now = time.time()
        if now < self.next_board:
            return []
        self.next_board = now + self.a.board_every
        rows = board_coins(self.get(f"{self.BOARD_URL}?limit={self.a.top}"), self.a.top)
        if not rows:
            log(f"lista {self.LIST_NAME} niedostepna - pomijam cykl")
            return []
        first_read = not self.st["board"]["ts"]
        self.st["board"]["ts"] = int(now)
        seen = self.st["board"]["first_seen"]
        for k in [k for k, v in seen.items() if now - v["ts"] > 48 * 3600]:
            del seen[k]
        out, watch = [], []
        for rank, c in rows:
            age_h, why = basic_check(c, self.a, now)
            if age_h >= self.a.max_age_h:
                continue  # stare monety pomijamy calkiem (nie pokazujemy)
            m, ch = c["mint"], c["chain_id"]
            sym = (c.get("symbol") or "").strip() or None
            fs = seen.setdefault(m, {"ts": int(now), "age_h": round(age_h, 2), "at_start": first_read})
            bars = None if why else self.bars(ch, m)
            n = min(self.act_n, len(bars or []))  # mloda moneta: ruch ceny z tylu swiec, ile ma (min. MIN_BARS)
            f, act = (trend_features(bars), activity(bars, n)) if bars and len(bars) >= MIN_BARS else (None, None)
            need = math.ceil(self.act_min * n / self.act_n)
            if not why:
                if not f or not act:
                    why.append("za mało świec do oceny trendu")
                elif act["range"] < self.a.min_range_1h:
                    why.append(f"wolna: zakres ceny {act['range']:.0%} w {act['n'] * self.slot // 60} min")
                elif act["active"] < need:
                    why.append(f"mało transakcji: obrót w {act['active']}/{act['n']} świecach")
                elif not is_rising(f):
                    why.append(f"trend {f['label']} ({f['score']}/6)" + (" — przegrzany" if f["overheated"] else ""))
            watch.append({"rank": rank, "mint": m, "chain": ch, "symbol": sym, "age_h": round(age_h, 2), "mc": c.get("usd_market_cap"),
                          "vol_1h": c.get("volume_1h_usd"), "liq": c.get("canonical_pool_liquidity_usd"), "holders": c.get("holder_count"),
                          "trend": f and {k: f[k] for k in ("label", "score", "overheated", "change_short", "change_long")},
                          "move": act, "listed": fs,
                          "bonding_curve": c.get("bonding_curve"), "complete": c.get("complete"),
                          "pool": c.get("pump_swap_pool") or c.get("pool_address"), "dec": c.get("base_decimals"),
                          "buy": not why, "why_not": why})
            if not why:
                out.append({"mint": m, "chain": ch, "symbol": sym,
                            "reason": f"{self.LIST_NAME} #{rank}, {age_h:.1f} h, MC ${(c.get('usd_market_cap') or 0) / 1000:.0f}k, "
                                      f"trend {f['label']} {f['score']}/6"})
        self.watch = watch
        return out

    def extra_summary(self):
        return {"watch": self.watch, "board_ts": self.st["board"]["ts"], "res": self.res, "interval_s": self.a.interval,
                "win_short": self.win_short, "win_long": self.win_long}


def parser():
    ap = hold_parser()
    ap.set_defaults(strategies="v0,v3", max_hold_h=2.0, name="popbot")
    ap.add_argument("--top", type=int, default=100, help="ile pierwszych monet z listy Popularne przegladamy")
    ap.add_argument("--max-age-h", type=float, default=12.0, help="kupujemy tylko monety mlodsze niz tyle godzin")
    ap.add_argument("--min-mc", type=float, default=30000.0)
    ap.add_argument("--min-vol-1h", type=float, default=10000.0)
    ap.add_argument("--min-liq", type=float, default=10000.0, help="plynnosc puli USD (gdy znana)")
    ap.add_argument("--min-holders", type=int, default=100)
    ap.add_argument("--max-top10", type=float, default=0.5, help="maks. udzial 10 najwiekszych portfeli (gdy znany)")
    ap.add_argument("--min-range-1h", type=float, default=0.25, help="min. zakres ceny w ostatniej godzinie (najwyzsza/najnizsza - 1)")
    ap.add_argument("--min-active-bars", type=int, default=9,
                    help="ile z 12 swiec 5 min ma miec obrot (przy innych swiecach przeliczane proporcjonalnie na godzine)")

    ap.add_argument("--board-every", type=float, default=60.0, help="co ile sekund czytamy liste")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota {a.name} (PAPIER, swiece {a.res}, cena co {a.interval:g} s): szybkie monety < {a.max_age_h:g} h z trendem rosnacym, maks. {a.max_hold_h:g} h w pozycji, strategie {a.strategies}, bez stop-lossa")
    PopBot(d, a).run()


if __name__ == "__main__":
    main()
