"""
Bot SWIEZE PUMPSWAP (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji). Eksperyment szybkiego tradingu.

Zrodlo: lista "graduated" pump.fun (frontend-api-v3 /coins/boards/graduated - monety po migracji, najswiezsze pierwsze),
czytana co --board-every s. Lista Popularne praktycznie nie ma monet tuz po migracji (najswiezsza miala ponad 3 h), stad
osobna lista.
Kupno, gdy moneta spelnia WSZYSTKIE warunki:
  * Solana, ma pule PumpSwap, migracja mniej niz --max-grad-min (10) minut temu,
  * posiadacze >= --min-holders (50), top 10 portfeli <= --max-top10, werdykt bezpieczenstwa pump.fun = allow (odsiewa smieci
    z 1 posiadaczem); MC, obrot i plynnosc z pump.fun tuz po migracji bywaja puste (np. MC $0k), wiec domyslnie ich nie filtrujemy,
  * nazwa nie jest zablokowana: zadna moneta o tej nazwie (male litery, bez znakow; kazdy mint) nie dala straty >= --rug-loss
    (50%) w ostatnich --rug-block-h (24) h - np. po zerze na jednej 'Jellykit' bot nie kupuje kolejnej kopii 'Jellykit',
  * opcjonalnie (--block-copies, domyslnie wylaczone): nazwa nie jest kopia innej, wczesniejszej monety (48 h; lista po migracji
    i Popularne). W danych z 2.12 taka blokada pominelaby 9 wejsc z wynikiem lacznym +$5,9 - dlatego tylko jako opcja,
  * opcjonalnie (--min-launch-grad-min, kopie gradfilt/gradpartf: 5): migracja co najmniej tyle minut po starcie monety -
    monety, ktore migrowaly w kilka minut od startu, czesto zeruja sie zaraz po migracji (2.12: 62% zer przy < 5 min),
  * cena rosnie: ostatnia swieca 1 min wyzej niz --momentum-bars swiec wczesniej i nie wiecej niz +100% (przegrzanie).
Szybkie wyjscie: +10% po kosztach albo ruchomy cel (-10% od szczytu, nie nizej niz +10%), najpozniej po --max-hold-h
(domyslnie 15 min), takze ze strata. Bez stop-lossa. Po sprzedazy ponowne kupno przy kolejnym odczycie, jesli moneta
nadal spelnia warunki (w tym < 10 min od migracji).
Ceny: strumien z wezla Solany (tools/price_stream.py) co ~1 s, gdy dziala; inaczej API pump.fun co --api-price-every s.

  python tools/grad_bot.py --dir paper_trading
"""
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, is_pump, log  # noqa: E402
from tools.pop_bot import PopBot, basic_check, board_coins, parser as pop_parser  # noqa: E402

GRADUATED = f"{PF}/coins/boards/graduated"
POPULAR = f"{PF}/coins/boards/trending"
NAME_TTL_S = 48 * 3600


def norm_name(sym):
    """Nazwa do porownan: male litery, tylko litery i cyfry (Jellykit == JELLYKIT == jelly-kit)."""
    return re.sub(r"[^0-9a-z]", "", (sym or "").lower())
SOL_PREFIX = "solana:"
GRAD_STRATEGIES = {
    "v0": {"name": "sprzedaż przy +10%", "trail": 0.0, "reentry": False},
    "v3": {"name": "ruchomy cel", "trail": 0.10, "reentry": False},
    # czesciowa realizacja zyskow (boty poppart, gradpart): 1/3 przy +50%, 1/3 przy +100%, reszta przy +150% (po kosztach)
    "p0": {"name": "częściowo +50/+100/+150%", "trail": 0.0, "reentry": False, "partials": [[0.5, 1 / 3], [1.0, 1 / 3], [1.5, 1 / 3]]},
    "p1": {"name": "częściowo +50/+100/+150%, reszta chroniona na +10%", "trail": 0.0, "reentry": False,
           "partials": [[0.5, 1 / 3], [1.0, 1 / 3], [1.5, 1 / 3]], "protect": 0.10},
}


CURVE_VENUES = ("pump", "pump_fun", "pumpfun", "bonding_curve", "meteora_dbc")


def trade_pool(get, chain, mint, grad_ts):
    """Pula po migracji (adres, gielda) z ostatnich transakcji pump.fun - od 3.12.2026 lista 'graduated' nie podaje juz
    pump_swap_pool / pool_address. Transakcja po migracji (>= grad_ts - 5 s), nie na krzywej."""
    j = get(f"{PF}/trades/{chain}/{mint}?limit=20")
    for t in ((j or {}).get("trades") or []) if isinstance(j, dict) else []:
        addr, venue = (t.get("pool") or {}).get("address"), str(t.get("venue") or "")
        if addr and (t.get("blockTimeMs") or 0) / 1000 >= grad_ts - 5 and venue not in CURVE_VENUES and "curve" not in venue:
            return addr, venue
    return None, None


class PoolCache:
    """Pule z transakcji: znaleziona zapamietana na stale (48 h), brak - ponowna proba po 15 s. Jedna pamiec na proces
    (shared): symulacje realne maja 17 strategii z tym samym zrodlem danych - osobne pamieci daly ~1000 zapytan do pump.fun
    na odczyt listy i zatrzymaly boty."""
    _shared = {}

    @classmethod
    def shared(cls, get):
        key = id(get)
        if key not in cls._shared:
            cls._shared[key] = cls(get)
        return cls._shared[key]

    def __init__(self, get):
        self.get, self.hit, self.miss = get, {}, {}

    def __call__(self, c, grad_ts, now):
        if c.get("pump_swap_pool"):
            return c["pump_swap_pool"], "pump_amm"
        if c.get("pool_address"):
            return c["pool_address"], None
        m = c["mint"]
        if m in self.hit:
            return self.hit[m][1:]
        if now - self.miss.get(m, 0) < 15:
            return None, None
        pool, venue = trade_pool(self.get, c.get("chain_id"), m, grad_ts)
        if pool:
            self.hit[m] = (now, pool, venue)
            for k in [k for k, v in self.hit.items() if now - v[0] > 48 * 3600]:
                del self.hit[k]
        else:
            self.miss[m] = now
            if len(self.miss) > 2000:
                self.miss = {k: v for k, v in self.miss.items() if now - v < 60}
        return pool, venue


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

    def migration_wakeup(self, now):
        """--fast-migrations: nowa migracja wykryta na zywo (tools/price_stream.py, migrations.json) -> lista czytana od razu,
        potem co --fast-board-every s przez --fast-board-s s (zamiast co --board-every)."""
        try:
            ev = json.loads((self.dir / "migrations.json").read_text(encoding="utf-8")).get("events") or []
        except (OSError, ValueError):
            return
        new = [e for e in ev if e.get("ts", 0) > getattr(self, "last_mig_ts", now - 60)]
        if new:
            self.last_mig_ts = max(e["ts"] for e in new)
            self.fast_until = now + self.a.fast_board_s
            self.next_board = 0

    def read_hub(self, now):
        """Wspolna lista (tools/signal_hub.py): nowy odczyt listy po migracji z pulami i swiecami albo None (bez zmian / nieaktualny)."""
        try:
            j = json.loads(Path(self.a.hub_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if j.get("seq") == getattr(self, "hub_seq", None):
            return None
        self.hub_seq = j.get("seq")
        if now - (j.get("ts") or 0) > 60:
            log("wspolna lista nieaktualna (> 60 s) - pomijam")
            return None
        return j

    def new_signals(self):
        now = time.time()
        hub = None
        if getattr(self.a, "hub_file", None):  # wspolna lista: wszystkie kopie decyduja na tym samym odczycie, w tej samej chwili
            hub = self.read_hub(now)
            if hub is None:
                return []
            rows = [(r["rank"], r["coin"]) for r in hub["rows"]]
            hub_rows = {r["coin"]["mint"]: r for r in hub["rows"]}
        else:
            if getattr(self.a, "fast_migrations", False):
                self.migration_wakeup(now)
            if now < self.next_board:
                return []
            fast = now < getattr(self, "fast_until", 0)
            self.next_board = now + (self.a.fast_board_every if fast else self.a.board_every)
            rows = board_coins(self.get(f"{GRADUATED}?limit={self.a.top}"), self.a.top)
        if not rows:
            log("lista monet po migracji niedostepna - pomijam cykl")
            return []
        first_read = not self.st["board"]["ts"]
        self.st["board"]["ts"] = int(now)
        seen = self.st["board"]["first_seen"]
        for k in [k for k, v in seen.items() if now - v["ts"] > 48 * 3600]:
            del seen[k]
        names = self.known_names(rows, now)
        blocked = self.rug_names(now)
        out, watch = [], []
        for rank, c in rows:
            grad_ts = (c.get("graduated_timestamp") or 0) / 1000
            grad_min = (now - grad_ts) / 60 if grad_ts else None
            if not str(c.get("chain_id", "")).startswith(SOL_PREFIX) or grad_min is None or grad_min >= self.a.max_grad_min:
                continue  # tylko Solana, swiezo po migracji
            if grad_min < getattr(self.a, "min_grad_min", 0.0):
                continue  # wariant z opoznionym wejsciem (np. 10-30 min po migracji) - za wczesnie
            pool, venue = (hub_rows[c["mint"]].get("pool"), hub_rows[c["mint"]].get("venue")) if hub else PoolCache.shared(self.get)(c, grad_ts, now)
            if not pool:
                continue  # jeszcze bez puli (brak transakcji po migracji) - kolejny odczyt
            m, ch = c["mint"], c["chain_id"]
            if venue == "pump_amm":
                is_pump(c)  # zapamietanie monety pump.fun bez koncowki "pump" (grupa, ceny)
            sym = (c.get("symbol") or "").strip() or None
            age_h, why = basic_check(c, self.a, now)
            if getattr(self.a, "pump_only", False) and not (is_pump(c) and venue == "pump_amm"):
                why.insert(0, "nie pump.fun (inny launchpad - płynność można wycofać)")
            created_ts = (c.get("created_timestamp") or 0) / 1000
            launch_grad = (grad_ts - created_ts) / 60 if created_ts else None
            if self.a.min_launch_grad_min and (launch_grad is None or launch_grad < self.a.min_launch_grad_min):
                why.insert(0, "migracja " + (f"{launch_grad:.1f} min" if launch_grad is not None else "?") + " po starcie monety")
            nm = norm_name(sym)
            if nm and nm in blocked:
                why.insert(0, f"nazwa {sym} po stracie {blocked[nm]:.0%} w ostatnich {self.a.rug_block_h:g} h")
            elif self.a.block_copies and nm and names.get(nm, {}).get("mint") not in (None, m):
                why.insert(0, f"kopia nazwy: {sym} była już wcześniej jako inna moneta")
            fs = seen.setdefault(m, {"ts": int(now), "age_h": round(age_h, 2), "at_start": first_read})
            self.creators = getattr(self, "creators", {})
            self.creators[m] = c.get("creator")
            bars = None if why else (hub_rows[m].get("bars") if hub else self.bars(ch, m))
            mom = momentum(bars, self.a.momentum_bars)
            if not why:
                if mom is None:
                    why.append("za mało świec")
                elif mom <= 0:
                    why.append(f"cena nie rośnie ({mom:+.0%} w {self.a.momentum_bars} min)")
                elif mom > self.a.max_momentum:
                    why.append(f"przegrzana ({mom:+.0%} w {self.a.momentum_bars} min)")
            watch.append({"rank": rank, "mint": m, "chain": ch, "symbol": sym, "age_h": round(age_h, 2), "grad_min": round(grad_min, 1), "launch_grad_min": None if launch_grad is None else round(launch_grad, 1),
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

    def known_names(self, rows, now):
        """Pierwsza moneta z dana nazwa (48 h): z listy po migracji przy kazdym odczycie i z listy Popularne co 10 min -
        kolejne monety o tej samej nazwie to zwykle kopie zerujace sie po kilku minutach (np. kilka 'Jellykit')."""
        reg = self.st.setdefault("names", {})
        for k in [k for k, v in reg.items() if now - v["ts"] > NAME_TTL_S]:
            del reg[k]
        if now - self.st.get("names_popular_ts", 0) >= 600:
            self.st["names_popular_ts"] = now
            for _, c in board_coins(self.get(f"{POPULAR}?limit=100"), 100):
                reg.setdefault(norm_name(c.get("symbol")), {"mint": c["mint"], "ts": now})
        # najpierw starsze migracje - pierwsza moneta z dana nazwa to ta, ktora migrowala wczesniej
        for _, c in sorted(rows, key=lambda rc: rc[1].get("graduated_timestamp") or 0):
            nm = norm_name(c.get("symbol"))
            if nm:
                reg.setdefault(nm, {"mint": c["mint"], "ts": now})
        reg.pop("", None)
        return reg

    def rug_names(self, now):
        """Nazwy monet, na ktorych dowolna strategia stracila >= --rug-loss w ostatnich --rug-block-h godzin -> {nazwa: wynik}."""
        out = {}
        for s in self.strats:
            for c in s.st["closed"]:
                if now - c["exit_ts"] <= self.a.rug_block_h * 3600 and c["result"] <= -self.a.rug_loss:
                    nm = norm_name(c.get("symbol"))
                    if nm:
                        out[nm] = min(out.get(nm, 0), c["result"])
        return out


def parser():
    ap = pop_parser()
    ap.set_defaults(name="gradbot", res="1m", interval=1.0, api_price_every=5.0, use_stream=True, board_every=15.0,
                    max_hold_h=0.25, min_mc=0.0, min_vol_1h=0.0, min_liq=0.0, min_holders=50)  # MC, obrot i plynnosc z pump.fun tuz po migracji sa niepelne (np. MC $0k) - nie filtrujemy po nich
    ap.add_argument("--hub-file", default=None, help="wspolna lista sygnalow (tools/signal_hub.py) zamiast wlasnego odczytu listy")
    ap.add_argument("--min-grad-min", type=float, default=0.0, help="kupujemy dopiero tyle minut po migracji (opoznione wejscie)")
    ap.add_argument("--max-grad-min", type=float, default=10.0, help="kupujemy tylko monety do tylu minut po migracji")
    ap.add_argument("--momentum-bars", type=int, default=3, help="cena ma rosnac w tylu ostatnich swiecach 1 min")
    ap.add_argument("--min-launch-grad-min", type=float, default=0.0,
                    help="kupujemy tylko monety, ktore migrowaly co najmniej tyle minut po starcie (0 = bez filtra)")
    ap.add_argument("--block-copies", action="store_true", help="pomijaj monety o nazwie wczesniejszej, innej monety")
    ap.add_argument("--rug-loss", type=float, default=0.50, help="strata, po ktorej blokujemy nazwe monety (kazdy mint)")
    ap.add_argument("--rug-block-h", type=float, default=24.0, help="na ile godzin blokujemy nazwe po takiej stracie")
    ap.add_argument("--fast-migrations", action="store_true", help="reaguj od razu na migracje wykryte na zywo (migrations.json)")
    ap.add_argument("--fast-board-every", type=float, default=2.0, help="po wykryciu migracji lista co tyle s")
    ap.add_argument("--fast-board-s", type=float, default=45.0, help="przez tyle s po wykryciu migracji")
    ap.add_argument("--pump-only", action="store_true", help="tylko monety pump.fun (pula PumpSwap z migracji, adres ...pump)")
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
