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
Strategie wyjscia (rownolegle, osobne wyniki): v0 sprzedaz przy +10% po kosztach, v3 ruchomy cel
(po +10% sprzedaz przy -10% od szczytu, nie nizej niz +10%).

  python tools/pop_bot.py --dir paper_trading
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, HoldBot, log, parser as hold_parser  # noqa: E402
from tools.trend import activity, is_rising, trend_features  # noqa: E402

BOARD = f"{PF}/coins/boards/trending"
POP_STRATEGIES = {
    "v0": {"name": "sprzedaż przy +10%", "trail": 0.0, "reentry": False},
    "v3": {"name": "ruchomy cel", "trail": 0.10, "reentry": False},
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

    def __init__(self, d, a, get=None, alerts=None):
        super().__init__(d, a, get, alerts)
        self.ENTRY_RULE = (f"moneta z listy Popularne młodsza niż {a.max_age_h:g} h, MC ≥ ${a.min_mc / 1000:g}k, obrót 1 h ≥ ${a.min_vol_1h / 1000:g}k, "
                           f"płynność ≥ ${a.min_liq / 1000:g}k, ≥ {a.min_holders} posiadaczy, top 10 ≤ {a.max_top10:.0%}, "
                           f"szybka (zakres ceny w 1 h ≥ {a.min_range_1h:.0%}, obrót w ≥ {a.min_active_bars}/12 świecach 5 min), "
                           f"trend ROSNĄCY; sprzedaż najpóźniej po {a.max_hold_h:g} h; po sprzedaży kupuje ponownie, jeśli trend dalej rośnie")
        self.st.setdefault("board", {"ts": 0})
        self.next_board = 0.0
        self.watch = []

    def new_signals(self):
        now = time.time()
        if now < self.next_board:
            return []
        self.next_board = now + self.a.board_every
        rows = board_coins(self.get(f"{BOARD}?limit={self.a.top}"), self.a.top)
        if not rows:
            log("lista Popularne niedostepna - pomijam cykl")
            return []
        self.st["board"]["ts"] = int(now)
        out, watch = [], []
        for rank, c in rows:
            age_h, why = basic_check(c, self.a, now)
            if age_h >= self.a.max_age_h:
                continue  # stare monety pomijamy calkiem (nie pokazujemy)
            m, ch = c["mint"], c["chain_id"]
            sym = (c.get("symbol") or "").strip() or None
            bars = None if why else self.bars(ch, m)
            f, act = (trend_features(bars), activity(bars)) if bars else (None, None)
            if not why:
                if not f or not act:
                    why.append("za mało świec do oceny trendu")
                elif act["range"] < self.a.min_range_1h:
                    why.append(f"wolna: zakres ceny w 1 h {act['range']:.0%}")
                elif act["active"] < self.a.min_active_bars:
                    why.append(f"mało transakcji: obrót w {act['active']}/{act['n']} świecach")
                elif not is_rising(f):
                    why.append(f"trend {f['label']} ({f['score']}/6)" + (" — przegrzany" if f["overheated"] else ""))
            watch.append({"rank": rank, "mint": m, "chain": ch, "symbol": sym, "age_h": round(age_h, 2), "mc": c.get("usd_market_cap"),
                          "vol_1h": c.get("volume_1h_usd"), "liq": c.get("canonical_pool_liquidity_usd"), "holders": c.get("holder_count"),
                          "trend": f and {k: f[k] for k in ("label", "score", "overheated", "change_short", "change_long")},
                          "move": act,
                          "buy": not why, "why_not": why})
            if not why:
                out.append({"mint": m, "chain": ch, "symbol": sym,
                            "reason": f"Popularne #{rank}, {age_h:.1f} h, MC ${(c.get('usd_market_cap') or 0) / 1000:.0f}k, "
                                      f"trend {f['label']} {f['score']}/6"})
        self.watch = watch
        return out

    def extra_summary(self):
        return {"watch": self.watch, "board_ts": self.st["board"]["ts"]}


def parser():
    ap = hold_parser()
    ap.set_defaults(strategies=",".join(POP_STRATEGIES), max_hold_h=2.0)
    ap.add_argument("--top", type=int, default=100, help="ile pierwszych monet z listy Popularne przegladamy")
    ap.add_argument("--max-age-h", type=float, default=12.0, help="kupujemy tylko monety mlodsze niz tyle godzin")
    ap.add_argument("--min-mc", type=float, default=30000.0)
    ap.add_argument("--min-vol-1h", type=float, default=10000.0)
    ap.add_argument("--min-liq", type=float, default=10000.0, help="plynnosc puli USD (gdy znana)")
    ap.add_argument("--min-holders", type=int, default=100)
    ap.add_argument("--max-top10", type=float, default=0.5, help="maks. udzial 10 najwiekszych portfeli (gdy znany)")
    ap.add_argument("--min-range-1h", type=float, default=0.25, help="min. zakres ceny w ostatniej godzinie (najwyzsza/najnizsza - 1)")
    ap.add_argument("--min-active-bars", type=int, default=9, help="min. liczba swiec 5 min z obrotem w ostatnich 12")
    ap.add_argument("--board-every", type=float, default=60.0, help="co ile sekund czytamy liste")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota POPULARNE (PAPIER): szybkie monety < {a.max_age_h:g} h z trendem rosnacym, maks. {a.max_hold_h:g} h w pozycji, strategie {a.strategies}, bez stop-lossa")
    PopBot(d, a).run()


if __name__ == "__main__":
    main()
