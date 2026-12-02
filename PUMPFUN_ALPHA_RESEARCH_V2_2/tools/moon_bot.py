"""
Bot +500% (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji). Strategia "loteryjna": wiekszosc wejsc
konczy sie strata, kilka-kilkanascie procent ma dac +500%.

Zrodlo: lista "Najwieksi gracze" pump.fun (/coins/boards/movers, wszystkie sieci), czytana co --board-every s.
Kupno - pierwszy sygnal danej monety (jedno wejscie na monete na --once-h godzin), gdy:
  * moneta mlodsza niz --max-age-h (12 h), werdykt bezpieczenstwa pump.fun = allow,
  * obrot w ostatniej godzinie >= --min-vol-1h ($10k), handel w kazdym 15-minutowym oknie ostatniej godziny,
  * cena w ostatniej godzinie wzrosla od --min-rise-1h (+100%) do --max-rise-1h (+300%) (swiece 5 min).
Wyjscie: m0 - calosc przy +500% po kosztach, najpozniej po --max-hold-h (24 h), bez stop-lossa;
         m1 - polowa przy +100%, reszta przy +500% (to samo ograniczenie czasu).
Podstawa (dataset 29.11-1.12, ok. 2 tys. tokenow, swiece 15 min, pierwszy sygnal na token): mlode aktywne tokeny po wzroscie
+100-300% w godzine - ok. 90 monet, 17-18% doszlo do +500% w 24 h, sredni wynik +53-58%, ale MEDIANA ok. -58%
(polowa wejsc traci ponad polowe). Proba mala i z wlasnego zbioru radaru; realne wypelnienia przy skokach gorsze.

  python tools/moon_bot.py --dir paper_trading
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, log  # noqa: E402
from tools.pop_bot import PopBot, basic_check, board_coins, parser as pop_parser  # noqa: E402

MOVERS = f"{PF}/coins/boards/movers"
MOON_STRATEGIES = {
    "m0": {"name": "całość przy +500%", "trail": 0.0, "reentry": False, "partials": [[5.0, 1.0]]},
    "m1": {"name": "połowa przy +100%, reszta przy +500%", "trail": 0.0, "reentry": False, "partials": [[1.0, 0.5], [5.0, 0.5]]},
}


def rise_and_activity(bars, slot):
    """Zmiana ceny w ostatniej godzinie i liczba 15-minutowych okien z handlem (z 4). bars: [(o, h, l, c, vol)]."""
    n = 3600 // slot
    if not bars or len(bars) < n + 1 or bars[-1 - n][3] <= 0:
        return None, 0
    q = max(1, 900 // slot)
    last = bars[-n:]
    active = sum(1 for i in range(0, n, q) if any(b[4] > 0 for b in last[i:i + q]))
    return bars[-1][3] / bars[-1 - n][3] - 1, active


class MoonBot(PopBot):
    NAME = "moonbot"
    STRATS = MOON_STRATEGIES

    def __init__(self, d, a, get=None, alerts=None):
        super().__init__(d, a, get, alerts)
        self.TITLE = "Bot +500%"
        self.ENTRY_RULE = (f"moneta z listy Najwięksi gracze młodsza niż {a.max_age_h:g} h, obrót 1 h ≥ ${a.min_vol_1h / 1000:g}k, "
                           f"handel w każdym kwadransie ostatniej godziny, wzrost ceny w 1 h od +{a.min_rise_1h:.0%} do +{a.max_rise_1h:.0%}; "
                           f"jedno wejście na monetę; sprzedaż przy +500% albo po {a.max_hold_h:g} h")

    def traded_recently(self, mint, now):
        for s in self.strats:
            if any(p["mint"] == mint for p in s.st["open"]):
                return True
            if any(c["mint"] == mint and now - c["entry_ts"] < self.a.once_h * 3600 for c in s.st["closed"]):
                return True
        return False

    def new_signals(self):
        now = time.time()
        if now < self.next_board:
            return []
        self.next_board = now + self.a.board_every
        rows = board_coins(self.get(f"{MOVERS}?limit={self.a.top}"), self.a.top)
        if not rows:
            log("lista Najwieksi gracze niedostepna - pomijam cykl")
            return []
        self.st["board"]["ts"] = int(now)
        out, watch = [], []
        for rank, c in rows:
            age_h, why = basic_check(c, self.a, now)
            if age_h >= self.a.max_age_h:
                continue
            m, ch = c["mint"], c["chain_id"]
            sym = (c.get("symbol") or "").strip() or None
            if self.traded_recently(m, now):
                why.insert(0, "już kupiona (jedno wejście na monetę)")
            bars = None if why else self.bars(ch, m)
            rise, active = rise_and_activity(bars, self.slot) if bars else (None, 0)
            if not why:
                if rise is None:
                    why.append("za mało świec (moneta < 1 h)")
                elif active < 4:
                    why.append(f"handel tylko w {active}/4 kwadransach")
                elif not (self.a.min_rise_1h <= rise <= self.a.max_rise_1h):
                    why.append(f"wzrost 1 h {rise:+.0%} (poza +{self.a.min_rise_1h:.0%}…+{self.a.max_rise_1h:.0%})")
            watch.append({"rank": rank, "mint": m, "chain": ch, "symbol": sym, "age_h": round(age_h, 2), "mc": c.get("usd_market_cap"),
                          "vol_1h": c.get("volume_1h_usd"), "liq": c.get("canonical_pool_liquidity_usd"), "holders": c.get("holder_count"),
                          "rise_1h": None if rise is None else round(rise, 4), "bonding_curve": c.get("bonding_curve"),
                          "complete": c.get("complete"), "pool": c.get("pump_swap_pool") or c.get("pool_address"), "dec": c.get("base_decimals"),
                          "buy": not why, "why_not": why})
            if not why:
                out.append({"mint": m, "chain": ch, "symbol": sym,
                            "reason": f"Najwięksi gracze #{rank}, {age_h:.1f} h, wzrost 1 h {rise:+.0%}, obrót 1 h ${(c.get('volume_1h_usd') or 0) / 1000:.0f}k"})
        self.watch = watch
        return out


def parser():
    ap = pop_parser()
    ap.set_defaults(name="moonbot", strategies="m0,m1", res="5m", max_hold_h=24.0, use_stream=True, api_price_every=5.0,
                    min_mc=0.0, min_liq=0.0, min_holders=0, max_top10=1.0, min_vol_1h=10000.0)
    ap.add_argument("--min-rise-1h", type=float, default=1.0, help="min. wzrost ceny w ostatniej godzinie (1.0 = +100%%)")
    ap.add_argument("--max-rise-1h", type=float, default=3.0, help="maks. wzrost ceny w ostatniej godzinie (3.0 = +300%%)")
    ap.add_argument("--once-h", type=float, default=48.0, help="jedno wejscie na monete w tylu godzinach")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota +500% (PAPIER): wzrost 1 h +{a.min_rise_1h:.0%}..+{a.max_rise_1h:.0%}, wyjscie +500% albo po {a.max_hold_h:g} h")
    MoonBot(d, a).run()


if __name__ == "__main__":
    main()
