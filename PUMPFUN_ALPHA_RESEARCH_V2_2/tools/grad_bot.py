"""
Bot SWIEZE PUMPSWAP (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji). Eksperyment szybkiego tradingu.

Zrodlo: lista "graduated" pump.fun (frontend-api-v3 /coins/boards/graduated - monety po migracji, najswiezsze pierwsze),
czytana co --board-every s. Lista Popularne praktycznie nie ma monet tuz po migracji (najswiezsza miala ponad 3 h), stad
osobna lista.
Kupno, gdy moneta spelnia WSZYSTKIE warunki:
  * Solana, ma pule PumpSwap, migracja mniej niz --max-grad-min (10) minut temu,
  * posiadacze >= --min-holders (50), top 10 portfeli <= --max-top10, werdykt bezpieczenstwa pump.fun = allow (odsiewa smieci
    z 1 posiadaczem); MC, obrot i plynnosc z pump.fun tuz po migracji bywaja puste (np. MC $0k), wiec domyslnie ich nie filtrujemy,
  * cena rosnie: ostatnia swieca 1 min wyzej niz --momentum-bars swiec wczesniej i nie wiecej niz +100% (przegrzanie).
Szybkie wyjscie: +10% po kosztach albo ruchomy cel (-10% od szczytu, nie nizej niz +10%), najpozniej po --max-hold-h
(domyslnie 15 min), takze ze strata. Bez stop-lossa. Po sprzedazy ponowne kupno przy kolejnym odczycie, jesli moneta
nadal spelnia warunki (w tym < 10 min od migracji).
Ceny: strumien z wezla Solany (tools/price_stream.py) co ~1 s, gdy dziala; inaczej API pump.fun co --api-price-every s.

  python tools/grad_bot.py --dir paper_trading
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, log  # noqa: E402
from tools.pop_bot import PopBot, basic_check, board_coins, parser as pop_parser  # noqa: E402

GRADUATED = f"{PF}/coins/boards/graduated"
SOL_PREFIX = "solana:"
GRAD_STRATEGIES = {
    "v0": {"name": "sprzedaż przy +10%", "trail": 0.0, "reentry": False},
    "v3": {"name": "ruchomy cel", "trail": 0.10, "reentry": False},
    # czesciowa realizacja zyskow (boty poppart, gradpart): 1/3 przy +50%, 1/3 przy +100%, reszta przy +150% (po kosztach)
    "p0": {"name": "częściowo +50/+100/+150%", "trail": 0.0, "reentry": False, "partials": [[0.5, 1 / 3], [1.0, 1 / 3], [1.5, 1 / 3]]},
    "p1": {"name": "częściowo +50/+100/+150%, reszta chroniona na +10%", "trail": 0.0, "reentry": False,
           "partials": [[0.5, 1 / 3], [1.0, 1 / 3], [1.5, 1 / 3]], "protect": 0.10},
}


def momentum(bars, n):
    """Zmiana ceny w ostatnich n swiecach (zamkniecie ostatniej / zamkniecie n swiec wczesniej - 1) albo None."""
    if not bars or len(bars) < n + 1 or bars[-1 - n][3] <= 0:
        return None
    return bars[-1][3] / bars[-1 - n][3] - 1


class GradBot(PopBot):
    NAME = "gradbot"
    STRATS = GRAD_STRATEGIES

    def __init__(self, d, a, get=None, alerts=None):
        super().__init__(d, a, get, alerts)
        self.TITLE = "Bot ŚWIEŻE PUMPSWAP"
        self.ENTRY_RULE = (f"moneta Solana tuż po migracji na PumpSwap (< {a.max_grad_min:g} min), ≥ {a.min_holders} posiadaczy, "
                           f"top 10 ≤ {a.max_top10:.0%}, cena rośnie w ostatnich {a.momentum_bars} min (nie więcej niż +{a.max_momentum:.0%}); "
                           f"sprzedaż najpóźniej po {a.max_hold_h * 60:g} min")

    def new_signals(self):
        now = time.time()
        if now < self.next_board:
            return []
        self.next_board = now + self.a.board_every
        rows = board_coins(self.get(f"{GRADUATED}?limit={self.a.top}"), self.a.top)
        if not rows:
            log("lista monet po migracji niedostepna - pomijam cykl")
            return []
        first_read = not self.st["board"]["ts"]
        self.st["board"]["ts"] = int(now)
        seen = self.st["board"]["first_seen"]
        for k in [k for k, v in seen.items() if now - v["ts"] > 48 * 3600]:
            del seen[k]
        out, watch = [], []
        for rank, c in rows:
            grad_ts = (c.get("graduated_timestamp") or 0) / 1000
            grad_min = (now - grad_ts) / 60 if grad_ts else None
            pool = c.get("pump_swap_pool") or c.get("pool_address")
            if not str(c.get("chain_id", "")).startswith(SOL_PREFIX) or not pool or grad_min is None or grad_min >= self.a.max_grad_min:
                continue  # tylko Solana z pula PumpSwap, swiezo po migracji
            m, ch = c["mint"], c["chain_id"]
            sym = (c.get("symbol") or "").strip() or None
            age_h, why = basic_check(c, self.a, now)
            fs = seen.setdefault(m, {"ts": int(now), "age_h": round(age_h, 2), "at_start": first_read})
            bars = None if why else self.bars(ch, m)
            mom = momentum(bars, self.a.momentum_bars)
            if not why:
                if mom is None:
                    why.append("za mało świec")
                elif mom <= 0:
                    why.append(f"cena nie rośnie ({mom:+.0%} w {self.a.momentum_bars} min)")
                elif mom > self.a.max_momentum:
                    why.append(f"przegrzana ({mom:+.0%} w {self.a.momentum_bars} min)")
            watch.append({"rank": rank, "mint": m, "chain": ch, "symbol": sym, "age_h": round(age_h, 2), "grad_min": round(grad_min, 1),
                          "mc": c.get("usd_market_cap"), "vol_1h": c.get("volume_1h_usd"), "liq": c.get("canonical_pool_liquidity_usd"),
                          "holders": c.get("holder_count"), "momentum": None if mom is None else round(mom, 4), "listed": fs,
                          "bonding_curve": c.get("bonding_curve"), "complete": True, "pool": pool, "dec": c.get("base_decimals"),
                          "buy": not why, "why_not": why})
            if not why:
                out.append({"mint": m, "chain": ch, "symbol": sym,
                            "reason": f"po migracji {grad_min:.1f} min, MC ${(c.get('usd_market_cap') or 0) / 1000:.0f}k, "
                                      f"cena {mom:+.0%} w {self.a.momentum_bars} min"})
        self.watch = watch
        return out


def parser():
    ap = pop_parser()
    ap.set_defaults(name="gradbot", res="1m", interval=1.0, api_price_every=5.0, use_stream=True, board_every=15.0,
                    max_hold_h=0.25, min_mc=0.0, min_vol_1h=0.0, min_liq=0.0, min_holders=50)  # MC, obrot i plynnosc z pump.fun tuz po migracji sa niepelne (np. MC $0k) - nie filtrujemy po nich
    ap.add_argument("--max-grad-min", type=float, default=10.0, help="kupujemy tylko monety do tylu minut po migracji")
    ap.add_argument("--momentum-bars", type=int, default=3, help="cena ma rosnac w tylu ostatnich swiecach 1 min")
    ap.add_argument("--max-momentum", type=float, default=1.0,
                    help="nie kupujemy, gdy cena wzrosla bardziej niz tyle w --momentum-bars swiecach (gradsafe: 0.30)")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota SWIEZE PUMPSWAP (PAPIER): monety < {a.max_grad_min:g} min po migracji, maks. {a.max_hold_h * 60:g} min w pozycji, "
        f"strategie {a.strategies}")
    GradBot(d, a).run()


if __name__ == "__main__":
    main()
