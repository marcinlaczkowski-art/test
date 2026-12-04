"""
Bot LIVEPART - test na zywo strategii gradpart p1 (swieze PumpSwap, sprzedaz czesciami +50/+100/+150%, reszta chroniona na +10%,
najdluzej 60 min) z prawdziwymi transakcjami za --stake (domyslnie $5).

Decyzje (kupno / sprzedaz) sa dokladnie takie jak w bocie gradpart p1 (te same ceny ze strumienia, ten sam wynik "papierowy"),
a dodatkowo kazda decyzja jest wykonywana przez Jupitera:
  * NA SUCHO (domyslnie): tylko wycena - ile tokenow / SOL daloby kupno lub sprzedaz w tej chwili (bez podpisu i wysylki),
  * NA ZYWO: wylacznie gdy jednoczesnie --live, LIVE_TRADING=YES i plik klucza --keypair (osobny portfel z malym saldem).
Zabezpieczenia (blokuja tylko NOWE kupna; sprzedaz otwartych pozycji dziala zawsze):
  * plik {dir}/livepart_STOP - wylacznik awaryjny (touch, zeby zatrzymac kupowanie; usun, zeby wznowic),
  * dzienny limit straty --daily-loss-usd (zrealizowany wynik dzisiejszych pozycji, UTC), limit kupn na dzien --max-buys-day,
  * najwyzej --max-open otwartych pozycji, rezerwa SOL na oplaty --reserve-sol,
  * nieudana sprzedaz jest ponawiana (co --retry-every-s s), puste konto tokena jest zamykane (kaucja wraca).

  python tools/live_bot.py --dir paper_trading            # na sucho
  LIVE_TRADING=YES python tools/live_bot.py --dir /data/paper --live --keypair /data/keys/livepart.json
"""
import copy
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.grad_bot import GRAD_STRATEGIES, GradBot, parser as grad_parser  # noqa: E402
from tools.hold_bot import PF, PUMP_MINTS, Strategy, log, tp_price  # noqa: E402
from tools.live_exec import WSOL, Executor  # noqa: E402
from tools import live_profiles as LP  # noqa: E402
from tools import net_stats  # noqa: E402

LAMPORTS = 10 ** 9
SOL_CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
NOT_SELECTED = "strategia nie jest wybrana"
PF_TTL = (("/coins/boards/", 5.0), ("/candles/", 10.0), ("/trades/", 0.9))


# pozycje (bot, mint, wejscie) z fikcyjna wycena sprzedazy (Jupiter wielokrotnie powyzej rynku) - poza wynikami, zapis w 'void'
_FAKE = "fikcyjna wycena sprzedaży (Jupiter: {}x powyżej cen transakcji w tej chwili)"
DUMP_TRADES = {}  # mint -> (czas, transakcje): jedno zapytanie na monete na --dump-check-s dla wszystkich strategii w procesie
VOID_POS = {("realpaper2-gradpartf-p0", "AaCiMZU1w13G43Q4u5PPJHDUrzc32a47TYbKSBG3Z5TM", 1796261689): _FAKE.format(7),
            ("realpaper2-gradpartf-p1", "AaCiMZU1w13G43Q4u5PPJHDUrzc32a47TYbKSBG3Z5TM", 1796261666): _FAKE.format(7),
            ("realpaper2-gradpartf-p1", "DVSjDY9ngx3h9n1yixKgczAfy21qmVoVz9XMLCFJLDiY", 1796262841): _FAKE.format(6)}


def group(mint):
    """pump.fun (adres ...pump) albo inny launchpad - osobne wyniki."""
    return "pump" if mint.endswith("pump") or mint in PUMP_MINTS else "inne"


def open_value_usd(p, sol_usd):
    """Realny wynik otwartej pozycji (USD), gdyby sprzedac teraz: SOL juz odzyskany + pozostale tokeny po ostatniej (realnej)
    cenie - wydany SOL. None, gdy pozycja nie ma jeszcze wykonanego kupna."""
    lv = p.get("live") or {}
    if not lv.get("sol_in") or lv.get("pending_buy") or not sol_usd:
        return None
    toks = (lv.get("tokens_left") or 0) / 10 ** lv.get("dec", 6)
    return lv.get("sol_out", 0) / 1e9 * sol_usd + toks * (p.get("last") or 0) - lv["sol_in"] / 1e9 * sol_usd


def count_buys(buys, t0, mode):
    """Kupna od t0 w danym trybie (wpisy [czas, tryb]; stare wpisy bez trybu - sprzed handlu na zywo - pomijamy)."""
    return sum(1 for t in buys if isinstance(t, list) and t[0] >= t0 and t[1] == mode)


def day_start(now):
    d = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp()


class LiveStrategy(Strategy):
    bot = None  # ustawiane przez LiveBot

    def enter(self, mint, chain, symbol, why, reentry=False, confirmed=False):
        block = self.bot.buy_block() if self.bot else "brak bota"
        if block:
            if any(p["mint"] == mint for p in self.st["open"]):
                return None
            self.bot.note_blocked(mint, symbol, block)
            return None
        cb = self.bot.coin_block(mint) if self.bot else None
        if cb:
            self.bot.note_blocked(mint, symbol, cb)
            return None
        p = super().enter(mint, chain, symbol, why, reentry, confirmed)
        if not p:
            return None
        if not self.bot.execute_buy(p):
            self.st["open"].remove(p)
            return None
        sp = self.bot.stream.get(mint) or {}
        if sp.get("src") == "damm" and sp.get("liq_sol") is not None:
            p["live"]["liq_max"] = p["live"]["liq_entry"] = sp["liq_sol"]  # punkt odniesienia dla odplywu plynnosci
        return p

    def update_positions(self):
        """Pozycje z kupnem jeszcze w drodze (opoznienie wykonania) nie sa oceniane: decyzja o sprzedazy przed kupnem dawala fikcyjne
        zyski papierowe (np. +10-29% w 2-4 s na monetach z cena skaczaca o +-10%) i anulowanie kupna - bot ocenia je po wykonaniu."""
        pend = [p for p in self.st["open"] if (p.get("live") or {}).get("pending_buy")]
        if not pend:
            return super().update_positions()
        keep = self.st["open"]
        self.st["open"] = [p for p in keep if p not in pend]
        try:
            super().update_positions()
        finally:
            rest = self.st["open"]
            self.st["open"] = [p for p in keep if p in pend or p in rest] + [p for p in rest if p not in keep]

    def update_partials(self, p, price, timeout):
        before = p.get("parts_left", 1.0)
        super().update_partials(p, price, timeout)
        sold = before - p.get("parts_left", 1.0)
        if sold > 1e-9 and p in self.st["open"]:  # zamkniecie (close) samo sprzedaje cala reszte
            self.bot.execute_sell(p, sold, final=False)

    def close(self, p, price, reason):
        if p.get("live"):
            self.bot.execute_sell(p, None, final=True)
        super().close(p, price, reason)


class LiveBot(GradBot):
    NAME = "livepart"
    STRATS = GRAD_STRATEGIES
    STRATEGY_CLS = LiveStrategy

    def __init__(self, d, a, get=None, alerts=None, executor=None, runner=None, profile=None):
        super().__init__(d, a, get, alerts)
        self.runner, self.profile = runner, profile
        if len(self.strats) != 1:
            raise SystemExit("bot livepart obsluguje dokladnie jedna strategie (np. --strategies p1)")
        self.ex = executor or Executor.from_args(a, os.environ)
        self.mode = "NA ŻYWO" if self.ex.live else "NA SUCHO"
        self.TITLE = "Bot LIVE — świeże PumpSwap częściami"
        for s in self.strats:
            s.bot = self
        lv = self.st.setdefault("live", {})
        for k, v in (("failed", []), ("retry", []), ("blocked", 0), ("buys", []), ("pending", [])):
            lv.setdefault(k, v)
        self.lv = lv
        name = getattr(a, "name", None)
        for s in self.strats:
            why = lambda p: VOID_POS.get((name, p["mint"], p.get("entry_ts")))  # noqa: E731
            bad = [p for p in s.st["closed"] if why(p)]
            if bad:
                s.st["closed"] = [p for p in s.st["closed"] if not why(p)]
                s.st.setdefault("void", []).extend({"mint": p["mint"], "entry_ts": p["entry_ts"], "why": why(p),
                                                    "pnl_usd": (p.get("live") or {}).get("pnl_usd")} for p in bad)
        for s in self.strats:  # monety pump.fun bez koncowki "pump" z zapisanych pozycji (po restarcie)
            PUMP_MINTS.update(p["mint"] for p in s.st["open"] if (p.get("live") or {}).get("group") == "pump")
        self.balance = (0.0, None)
        self.blocked_seen = set()
        self.calib = {}  # mint -> (czas wyceny, wycena / cena strumienia)
        self.bl_cache = {}
        if not runner:
            log(f"bot livepart: tryb {self.mode}" + (f" (powod: {self.ex.why_dry})" if not self.ex.live else f", portfel {self.ex.pubkey}"))

    def lim(self, k):
        """Limit z ustawien strony (bot z wyborem strategii) albo z argumentow."""
        return self.runner.cfg[k] if self.runner else getattr(self.a, k)

    # --- zabezpieczenia ---
    def stop_file(self):
        return self.dir / f"{self.NAME}_STOP"

    def pnl_since(self, t0):
        out = 0.0
        for s in self.strats:
            for c in s.st["closed"]:
                lv = c.get("live") or {}
                if c.get("exit_ts", 0) >= t0 and lv.get("mode") == self.mode and lv.get("pnl_usd") is not None:
                    out += lv["pnl_usd"]
        return out

    def sol_balance(self, fresh=False):
        ts, v = self.balance
        if fresh or v is None or time.time() - ts > 30:
            v = self.ex.sol_balance()
            self.balance = (time.time(), v)
        return v

    def buy_block(self):
        if self.runner:
            return self.runner.buy_block(self)
        now = time.time()
        if self.stop_file().exists():
            return f"wyłącznik awaryjny ({self.stop_file().name})"
        if -self.pnl_since(day_start(now)) >= self.a.daily_loss_usd:
            return f"dzienny limit straty ${self.a.daily_loss_usd:g}"
        if count_buys(self.lv["buys"], day_start(now), self.mode) >= self.a.max_buys_day:
            return f"limit {self.a.max_buys_day} kupn dziennie"
        if not self.ex.sol_usd():
            return "brak kursu SOL"
        if self.ex.live:
            bal = self.sol_balance()
            need = (self.a.stake / self.ex.sol_usd() + self.a.reserve_sol) * LAMPORTS
            if bal is None or bal < need:
                return f"za mało SOL w portfelu ({(bal or 0) / LAMPORTS:.4f} SOL)"
        return None

    def coin_block(self, mint):
        """--blacklist: odrzuca monety z twórcą albo >= 2 z pierwszych 20 kupujących na czarnej liście (Bot V3, wallet_memory.json + lista
        startowa z repozytorium + przebudowywana na serwerze). Monety spoza pump.fun (Meteora): kupno tylko, gdy strumien widzi pule
        i jest w niej co najmniej --min-pool-sol SOL."""
        if getattr(self.a, "blacklist", 0):
            b = self.blacklist_block(mint)
            if b:
                return b
        if group(mint) == "pump" or self.a.min_pool_sol <= 0:
            return None
        sp = self.stream.get(mint) or {}
        if sp.get("src") != "damm" or sp.get("liq_sol") is None:
            return "brak danych o płynności puli (strumień)"
        if sp["liq_sol"] < self.a.min_pool_sol:
            return f"mało SOL w puli ({sp['liq_sol']:.1f} < {self.a.min_pool_sol:g})"
        return None

    def blacklist_block(self, mint):
        from tools.v3_bot import features, parse_trades  # tu, nie na gorze - v3_bot importuje ten modul
        mem = self.runner.memory() if self.runner else None
        if mem is None:
            return None
        hit = self.bl_cache.get(mint)
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        j = self.get(f"{PF}/trades/{SOL_CHAIN}/{mint}?limit=100")
        tr = parse_trades(j, self.ex.sol_usd() or 72.0)
        post = [t for t in tr if t["venue"] in ("pump_amm", "meteora_damm_v2")]
        t0 = min((t["ts"] for t in post), default=time.time())
        creator = getattr(self, "creators", {}).get(mint)
        f = features(tr, t0, creator, time.time())
        why = mem.block(creator, f["first20"], None)
        why = f"czarna lista: {why}" if why else None
        self.bl_cache[mint] = (time.time(), why)
        return why

    def liquidity_exits(self):
        """Odplyw SOL z puli (wyciagniecie plynnosci albo zrzut) - sprzedaz calosci od razu (monety spoza pump.fun)."""
        if self.a.liq_drop_exit <= 0:
            return
        for s in self.strats:
            for p in list(s.st["open"]):
                lv = p.get("live") or {}
                sp = self.stream.get(p["mint"]) or {}
                if group(p["mint"]) == "pump" or sp.get("src") != "damm" or sp.get("liq_sol") is None or not lv.get("tokens_left"):
                    continue
                liq = sp["liq_sol"]
                lv["liq_max"] = max(lv.get("liq_max") or 0, liq)
                lv["liq_now"] = liq
                if liq <= lv["liq_max"] * (1 - self.a.liq_drop_exit):
                    price, _ = self.price(p["chain"], p["mint"])
                    # cena papierowa: ostatnia transakcja sprzed wyciagniecia plynnosci zawyza wynik (np. Falcon +10% przy realnym -100%)
                    # - wartosc pozycji spada co najmniej w proporcji SOL w puli
                    px = min(price or p["last"], p["last"]) * (liq / lv["liq_max"] if lv["liq_max"] else 0.0)
                    s.close(p, px, f"odpływ płynności: SOL w puli {lv['liq_max']:.1f} → {liq:.1f}")

    def dump_exits(self):
        """Wyjscie przed zrzutem T2 (jak w Bocie V3): >= 3 z 10 najwiekszych kupujacych sprzed naszego wejscia sprzedaje w oknie 15 s
        -> sprzedaz calosci. Najwieksi kupujacy liczeni raz, z transakcji przed wejsciem (ostatnie 100). Sprawdzane co --dump-check-s s."""
        if not getattr(self.a, "dump_exit_t2", False):
            return
        now = time.time()
        for s in self.strats:
            for p in list(s.st["open"]):
                if p.get("closing") or now - p.get("dump_ts", 0) < self.a.dump_check_s:
                    continue
                p["dump_ts"] = now
                hit = DUMP_TRADES.get(p["mint"])
                if hit and now - hit[0] < self.a.dump_check_s:
                    tr = hit[1]
                else:
                    j = self.get(f"{PF}/trades/{SOL_CHAIN}/{p['mint']}?limit=100")
                    tr = []
                    for t in ((j or {}).get("trades") or [] if isinstance(j, dict) else []):
                        try:
                            tr.append({"ts": t["blockTimeMs"] / 1000, "side": t["side"], "trader": t["trader"]["address"],
                                       "sol": float(t.get("valueNative") or 0)})
                        except (KeyError, TypeError, ValueError):
                            continue
                    DUMP_TRADES[p["mint"]] = (now, tr)
                    if len(DUMP_TRADES) > 300:
                        for k in [k for k, v in DUMP_TRADES.items() if now - v[0] > 120]:
                            del DUMP_TRADES[k]
                if "early" not in p:
                    by = {}
                    for t in tr:
                        if t["side"] == "buy" and t["ts"] <= p["entry_ts"]:
                            by[t["trader"]] = by.get(t["trader"], 0) + t["sol"]
                    p["early"] = [a for a, _ in sorted(by.items(), key=lambda kv: -kv[1])][:10]
                early = set(p["early"])
                es = sorted((t for t in tr if t["side"] == "sell" and t["ts"] >= p["entry_ts"] and t["trader"] in early), key=lambda t: t["ts"])
                if any(len({u["trader"] for u in es[i:] if u["ts"] - t["ts"] <= 15}) >= 3 for i, t in enumerate(es)):
                    price, _ = self.price(p["chain"], p["mint"])
                    s.close(p, price or p["last"], "zrzut: T2: 3 duzi wcześni kupujący sprzedają w 15 s")

    def note_blocked(self, mint, symbol, why):
        """Sygnal pominiety przez zabezpieczenie - liczony i logowany raz na monete (sygnaly powtarzaja sie co cykl)."""
        if mint in self.blocked_seen or why == NOT_SELECTED:
            return
        self.blocked_seen.add(mint)
        self.lv["blocked"] += 1
        log(f"[live] {symbol or mint[:8]}: nie kupuje - {why}")

    def fail(self, p, side, r):
        row = {"ts": int(time.time()), "mint": p["mint"], "symbol": p.get("symbol"), "side": side, "error": r.get("error"), "sig": r.get("sig")}
        self.lv["failed"] = ([row] + self.lv["failed"])[:50]
        self.alerts.send("LIVE BLAD", f"{p.get('symbol') or p['mint'][:8]}: {side} nieudane ({r.get('error')})"
                         + (" - SPRAWDZ PORTFEL" if r.get("unknown") else ""), mint=p["mint"])

    # --- wykonanie ---
    def execute_buy(self, p):
        if not self.ex.live and self.a.sim_latency_s > 0:  # symulacja: transakcja wykona sie dopiero po opoznieniu
            p["live"] = {"mode": self.mode, "pending_buy": time.time() + self.a.sim_latency_s, "sol_in": 0, "tokens": 0, "tokens_left": 0,
                         "sol_out": 0, "refund": 0, "pnl_usd": None, "fills": [], "group": group(p["mint"])}
            buys = self.runner.st if self.runner else self.lv
            buys["buys"] = [t for t in buys["buys"] if (t[0] if isinstance(t, list) else t) >= day_start(time.time()) - 86400] + [[time.time(), self.mode]]
            return True
        return self.do_buy(p)

    def do_buy(self, p):
        sol_usd = self.ex.sol_usd()
        lam = int(self.a.stake / sol_usd * LAMPORTS)
        dec = self.ex.decimals(p["mint"])

        def gap(q):  # cena z wyceny Jupitera wobec ceny, przy ktorej bot podjal decyzje
            out = int(q["outAmount"]) / 10 ** dec
            fill = lam / LAMPORTS * sol_usd / out if out else float("inf")
            if fill > p["entry"] * (1 + self.lim("max_entry_gap")):
                return f"cena kupna {fill / p['entry'] - 1:+.0%} wobec ceny bota (limit +{self.lim('max_entry_gap'):.0%})"
            return None
        r = self.ex.swap(WSOL, p["mint"], lam, max_impact=self.lim("max_impact"), check=gap)
        if r.get("unknown") and r.get("sig"):  # wyslana, ale bez potwierdzenia: zakladamy kupno wg wyceny, sprawdzamy w tle
            self.fail(p, "kupno", r)
            r = {**r, "ok": True, "out_amount": r.get("quote_out"), "unconfirmed": True}
        if not r.get("ok") or not r.get("out_amount"):
            self.fail(p, "kupno", r)
            return False
        spent = r.get("sol_spent", lam) + (self.a.sim_fee_lamports if r.get("dry") else 0)  # symulacja: oplata sieci
        tokens = int(r["out_amount"])
        fill = spent / LAMPORTS * sol_usd / (tokens / 10 ** dec)
        p["live"] = {**(p.get("live") or {}), "mode": self.mode, "sol_usd_entry": sol_usd, "sol_in": spent, "tokens": tokens, "tokens_left": tokens,
                     "dec": dec, "sol_out": 0, "refund": 0, "fill_entry": fill, "slip_entry": fill / p["entry"] - 1, "pnl_usd": None,
                     "group": group(p["mint"]),
                     "fills": [{"ts": int(time.time()), "side": "kupno", "sol": spent, "tokens": tokens, "impact": r.get("impact"),
                                "route": r.get("route"), "sig": r.get("sig")}]}
        p["live"].pop("pending_buy", None)
        if self.a.quote_prices:  # dalsze decyzje od realnej ceny kupna i realnych cen sprzedazy
            s = self.strats[0]
            p["signal_entry"], p["entry"] = p["entry"], fill
            p["target"] = tp_price(fill, s.partials[0][0] if s.partials else self.a.take_profit, self.a.cost)
            p["last"] = p["max"] = p["min"] = fill
            p["unreal"] = 0.0
        if r.get("unconfirmed"):
            p["live"]["unconfirmed"] = r["sig"]
            self.lv.setdefault("pending", []).append({"key": f"{p['mint']}:{p['entry_ts']}", "sig": r["sig"], "side": "kupno", "ts": time.time()})
        if not r.get("dry") or self.a.sim_latency_s <= 0:
            buys = self.runner.st if self.runner else self.lv
            buys["buys"] = [t for t in buys["buys"] if (t[0] if isinstance(t, list) else t) >= day_start(time.time()) - 86400] + [[time.time(), self.mode]]
        self.balance = (0.0, None)
        self.alerts.send("LIVE KUPNO", f"{p.get('symbol') or p['mint'][:8]}: {self.mode} kupno za {spent / LAMPORTS:.4f} SOL "
                         f"(${spent / LAMPORTS * sol_usd:.2f}), cena {fill:.6g} USD ({p['live']['slip_entry']:+.1%} wobec ceny bota)",
                         mint=p["mint"])
        return True

    def execute_sell(self, p, frac, final):
        lv = p.get("live")
        if lv and lv.get("pending_buy"):  # sprzedaz przed wykonaniem kupna - kupno anulowane
            lv.pop("pending_buy")
            lv.update(cancelled=True, pnl_usd=0.0, pnl_sol=0, result=0.0)
            return
        if not lv or lv["tokens_left"] <= 0:
            return
        if not self.ex.live and self.a.sim_latency_s > 0:
            lv.setdefault("sim_sells", []).append({"due": time.time() + self.a.sim_latency_s, "frac": frac, "final": final})
            return
        self.sell_now(p, frac, final)

    def sell_now(self, p, frac, final):
        lv = p["live"]
        if lv["tokens_left"] <= 0:
            return
        amount = lv["tokens_left"] if final else min(lv["tokens_left"], int(lv["tokens"] * frac))
        if final and self.ex.live:
            bal = self.ex.token_balance(p["mint"])
            if bal is not None:
                amount = min(amount, bal)  # nie wiecej niz wlasne tokeny - ta sama moneta moze byc w kilku strategiach
        if amount <= 0:
            lv["tokens_left"] = 0
            self.finish(p)
            return
        self.sell_amount(p, lv, amount, final)

    def sell_amount(self, p, lv, amount, final):
        r = self.ex.swap(p["mint"], WSOL, amount, max_impact=self.a.max_sell_impact)
        self.last_sell = r
        if not r.get("ok"):
            self.fail(p, "sprzedaż", r)
            key = f"{p['mint']}:{p['entry_ts']}"
            if not any(x["key"] == key for x in self.lv["retry"]):
                self.lv["retry"].append({"key": key, "mint": p["mint"], "symbol": p.get("symbol"), "amount": amount, "final": final,
                                         "tries": 1, "next": time.time() + self.a.retry_every_s, "sig": r.get("sig") if r.get("unknown") else None,
                                         "sig_ts": time.time()})
            return False
        return self.apply_sell(p, lv, r, amount, final)

    def apply_sell(self, p, lv, r, amount, final):
        sold = int(r.get("tokens_sold") or amount)
        got = int(r.get("sol_received", r.get("out_amount") or 0))
        if r.get("dry"):
            got = max(0, got - self.a.sim_fee_lamports)  # symulacja: oplata sieci
        lv["tokens_left"] = 0 if final else max(0, lv["tokens_left"] - sold)  # final = cala wlasna reszta (najwyzej saldo portfela)
        lv["sol_out"] += got
        lv["fills"].append({"ts": int(time.time()), "side": "sprzedaż", "sol": got, "tokens": sold, "impact": r.get("impact"),
                            "route": r.get("route"), "sig": r.get("sig")})
        if lv["tokens_left"] <= 0:
            self.finish(p)
        return True

    def finish(self, p):
        lv = p["live"]
        lv["refund"] += self.ex.close_empty(p["mint"])
        sol_usd = self.ex.sol_usd() or lv["sol_usd_entry"]
        lv["pnl_sol"] = lv["sol_out"] + lv["refund"] - lv["sol_in"]
        lv["pnl_usd"] = round(lv["pnl_sol"] / LAMPORTS * sol_usd, 4)
        lv["result"] = round(lv["pnl_sol"] / lv["sol_in"], 4) if lv["sol_in"] else None
        self.balance = (0.0, None)

    def price(self, chain, mint):
        """Z --quote-prices, dla trzymanych tokenow:
        * monety pump.fun (pula PumpSwap, plynnosci nie da sie wycofac): cena ze strumienia co ~1 s, przeliczona na realna cene
          sprzedazy wspolczynnikiem z ostatniej wyceny Jupitera (oplaty pul, wplyw na cene; odswiezany co --pump-quote-every-s),
        * inne monety: realna wycena sprzedazy z Jupitera co --quote-every-s (cena ostatniej transakcji po wycofaniu plynnosci
          'zamarza' i ukrywa wyzerowanie)."""
        if self.a.quote_prices:
            for s in self.strats:
                for p in s.st["open"]:
                    lv = p.get("live") or {}
                    if p["mint"] == mint and lv.get("tokens_left"):
                        r = self.held_price(mint, lv)
                        if r:
                            return r
        return super().price(chain, mint)

    def held_price(self, mint, lv):
        amount, dec = lv["tokens_left"], lv.get("dec", 6)
        sp = self.stream.get(mint)
        if sp and group(mint) != "pump" and sp.get("src") != "damm":
            sp = None
        if sp and sp.get("usd"):
            mid = float(sp["usd"])
            px = self.ex.exec_price(mint, amount, dec, self.a.pump_quote_every_s)
            hit = getattr(self.ex, "px_cache", {}).get(mint)
            cal = self.calib.get(mint)
            if px and hit and (not cal or cal[0] != hit[0]):  # nowa wycena - nowy wspolczynnik (wycena / cena strumienia teraz)
                cal = self.calib[mint] = (hit[0], px / mid)
            if cal and 0.5 <= cal[1] <= 1.05:
                self.src["stream_real"] = self.src.get("stream_real", 0) + 1
                return mid * cal[1], float(sp["ts"])
            if px:  # wycena mocno rozni sie od strumienia - wierzymy wycenie
                self.src["quote"] = self.src.get("quote", 0) + 1
                return px, time.time()
        px = self.ex.exec_price(mint, amount, dec, self.a.quote_every_s)
        if px:
            self.src["quote"] = self.src.get("quote", 0) + 1
            return px, time.time()
        return None

    def process_sim(self):
        """Symulacja: zlecenia kupna i sprzedazy wykonywane po opoznieniu (cena z wyceny w chwili wykonania)."""
        now = time.time()
        for s in self.strats:
            for p in list(s.st["open"]) + s.st["closed"][:100]:
                lv = p.get("live")
                if not lv:
                    continue
                if lv.get("pending_buy") and now >= lv["pending_buy"]:
                    if not self.do_buy(p):
                        lv.pop("pending_buy", None)
                        lv.update(cancelled=True, pnl_usd=0.0, pnl_sol=0, result=0.0)
                        if p in s.st["open"]:
                            s.st["open"].remove(p)
                for o in list(lv.get("sim_sells") or []):
                    if now >= o["due"]:
                        lv["sim_sells"].remove(o)
                        self.sell_now(p, o["frac"], o["final"])

    def find_pos(self, key):
        for s in self.strats:
            for p in s.st["open"] + s.st["closed"]:
                if f"{p['mint']}:{p['entry_ts']}" == key:
                    return p
        return None

    def retry_sells(self):
        now = time.time()
        for x in list(self.lv["retry"]):
            if now < x["next"]:
                continue
            p = self.find_pos(x["key"])
            if not p or not p.get("live") or p["live"]["tokens_left"] <= 0:
                self.lv["retry"].remove(x)
                continue
            if x.get("sig"):
                st = self.ex.status(x["sig"])
                if st == "ok":  # poprzednia sprzedaz jednak weszla - nie sprzedajemy drugi raz
                    self.lv["retry"].remove(x)
                    d = self.ex.deltas(x["sig"], p["mint"], WSOL) or {}
                    self.apply_sell(p, p["live"], {"ok": True, "sig": x["sig"], **d}, x["amount"], x["final"])
                    continue
                if st is None and now - x.get("sig_ts", now) < self.a.pending_max_s:
                    x["next"] = now + self.a.retry_every_s
                    continue
            amount = x["amount"]
            if x["final"] and self.ex.live:
                amount = min(p["live"]["tokens_left"], self.ex.token_balance(p["mint"]) or amount)
            self.lv["retry"].remove(x)
            if not self.sell_amount(p, p["live"], amount, x["final"]):
                y = next((r for r in self.lv["retry"] if r["key"] == x["key"]), None)
                if y:
                    y["tries"] = x["tries"] + 1
                    y["next"] = now + self.a.retry_every_s * min(y["tries"], 10)
                    imp = (getattr(self, "last_sell", None) or {}).get("impact")
                    if imp is not None and imp >= self.a.dead_impact and y["tries"] >= self.a.dead_tries:
                        self.write_off(p, y, imp)

    def write_off(self, p, x, impact):
        """Martwa moneta: sprzedaz odrzucana po --dead-tries probach z wplywem na cene >= --dead-impact (pula pusta) - reszta tokenow
        odpisana na 0 i koniec ponawiania. Na zywo tokeny zostaja w portfelu (spalenie i zwrot kaucji: tools/live_cleanup.py)."""
        lv = p["live"]
        self.lv["retry"].remove(x)
        lv["fills"].append({"ts": int(time.time()), "side": "odpis", "sol": 0, "tokens": lv["tokens_left"], "impact": impact,
                            "route": None, "sig": None})
        lv["tokens_left"], lv["written_off"] = 0, True
        self.finish(p)
        log(f"[live] {self.profile}: {p.get('symbol') or p['mint'][:8]} odpisana (wpływ {impact:.0%} po {x['tries']} próbach)")

    def reconcile(self):
        """Kupna wyslane bez potwierdzenia: po potwierdzeniu - faktyczne kwoty; odrzucone - pozycja usuwana; po --pending-max-s
        bez odpowiedzi - decyduje saldo tokena w portfelu (zeby kupione tokeny nigdy nie zostaly bez opieki bota)."""
        now = time.time()
        for x in list(self.lv.get("pending") or []):
            p = self.find_pos(x["key"])
            if not p or not p.get("live"):
                self.lv["pending"].remove(x)
                continue
            lv = p["live"]
            st = self.ex.status(x["sig"])
            if st is None and now - x["ts"] < self.a.pending_max_s:
                continue
            self.lv["pending"].remove(x)
            lv.pop("unconfirmed", None)
            if st == "ok":
                d = self.ex.deltas(x["sig"], WSOL, p["mint"]) or {}
                if d.get("out_amount"):
                    lv["tokens_left"] += d["out_amount"] - lv["tokens"]
                    lv["tokens"], lv["sol_in"] = d["out_amount"], d.get("sol_spent", lv["sol_in"])
                    lv["fill_entry"] = lv["sol_in"] / LAMPORTS * lv["sol_usd_entry"] / (lv["tokens"] / 10 ** lv["dec"])
                    lv["slip_entry"] = lv["fill_entry"] / p["entry"] - 1
                log(f"[live] {p.get('symbol') or p['mint'][:8]}: kupno potwierdzone pozniej")
                continue
            held = self.ex.token_balance(p["mint"]) if st is None else 0
            others = sum(q["live"]["tokens_left"] for s in self.strats for q in s.st["open"] if q is not p and q["mint"] == p["mint"] and q.get("live"))
            mine = max(0, (held or 0) - others)
            if mine > 0:
                lv["tokens"] = lv["tokens_left"] = mine
                log(f"[live] {p.get('symbol') or p['mint'][:8]}: kupno bez potwierdzenia, ale tokeny sa w portfelu - pozycja zostaje")
                continue
            lv.update(tokens_left=0, sol_in=0, sol_out=0, failed_buy=True)
            for s in self.strats:
                if p in s.st["open"]:
                    s.st["open"].remove(p)
            self.alerts.send("LIVE BLAD", f"{p.get('symbol') or p['mint'][:8]}: kupno nie weszlo - pozycja usunieta", mint=p["mint"])

    def step(self):
        try:
            self.load_stream()
            self.liquidity_exits()
        except Exception as e:  # noqa: BLE001
            log(f"[live] blad kontroli plynnosci: {type(e).__name__}: {e}")
        try:
            self.dump_exits()
        except Exception as e:  # noqa: BLE001
            log(f"[live] blad kontroli zrzutu: {type(e).__name__}: {e}")
        try:
            self.process_sim()
        except Exception as e:  # noqa: BLE001
            log(f"[live] blad symulacji: {type(e).__name__}: {e}")
        try:
            self.reconcile()
        except Exception as e:  # noqa: BLE001
            log(f"[live] blad sprawdzania kupn: {type(e).__name__}: {e}")
        try:
            self.retry_sells()
        except Exception as e:  # noqa: BLE001
            log(f"[live] blad ponawiania sprzedazy: {type(e).__name__}: {e}")
        super().step()

    def extra_summary(self):
        now = time.time()
        bal = self.sol_balance() if self.ex.live else None
        closed = [c for s in self.strats for c in s.st["closed"] if (c.get("live") or {}).get("mode") == self.mode]
        done = [c["live"]["pnl_usd"] for c in closed if c["live"].get("pnl_usd") is not None]
        return {**super().extra_summary(), "mode": self.mode,
                "live": {"mode": self.mode, "why_dry": None if self.ex.live else self.ex.why_dry, "wallet": self.ex.pubkey,
                         "sol_balance": None if bal is None else bal / LAMPORTS, "sol_usd": self.ex.sol_usd(), "stake_usd": self.a.stake,
                         "stop": self.stop_file().exists(), "daily_loss_usd": self.a.daily_loss_usd, "max_buys_day": self.a.max_buys_day,
                         "buys_today": count_buys(self.lv["buys"], day_start(now), self.mode), "pnl_today_usd": round(self.pnl_since(day_start(now)), 2),
                         "pnl_total_usd": round(sum(done), 2), "closed": len(done), "wins": sum(1 for x in done if x > 0),
                         "blocked": self.lv["blocked"], "retry": self.lv["retry"], "failed": self.lv["failed"][:20],
                         "slippage_bps": self.a.slippage_bps}}


class CachedGet:
    """Wspolne pobieranie z pump.fun dla wszystkich strategii: jedno zapytanie na adres w krotkim czasie, odstep 0.4 s."""

    def __init__(self, fetch=None):
        self.fetch = fetch or self.http_get
        self.cache, self.last = {}, 0.0

    def http_get(self, url):
        for a in range(2):
            gap = 1.0 if time.time() < getattr(self, "slow_until", 0) else 0.4  # po odmowie 429 przez 60 s wieksze odstepy
            w = gap - (time.time() - self.last)
            if w > 0:
                time.sleep(w)
            self.last = time.time()
            t0 = time.time()
            try:
                req = urllib.request.Request(url, headers={"accept": "application/json", "User-Agent": "research-client"})
                out = json.load(urllib.request.urlopen(req, timeout=20))
                net_stats.record(url, time.time() - t0)
                return out
            except urllib.error.HTTPError as e:
                net_stats.record(url, time.time() - t0, ok=False, code=e.code)
                if e.code != 429:
                    return None
                self.slow_until = time.time() + 60
                net_stats.wait(1.5)  # krotko - dlugie czekanie (10-30 s) zatrzymywalo caly cykl bota
            except Exception:  # noqa: BLE001
                net_stats.record(url, time.time() - t0, ok=False)
                time.sleep(2)
        return None

    def __call__(self, url):
        ttl = next((t for k, t in PF_TTL if k in url), 0.0)
        key = url.split("&to=")[0]  # swiece: adres zawiera biezacy czas
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        j = self.fetch(url)
        self.cache[key] = (time.time(), j)
        if len(self.cache) > 2000:
            self.cache = {k: v for k, v in self.cache.items() if time.time() - v[0] < 60}
        return j


class LiveRunner:
    """Bot livepart z wyborem strategii na stronie: kazda strategia (tools/live_profiles.py) to osobny LiveBot z wlasnym stanem
    (livepart-<bot>-<strategia>_state.json); wspolne: portfel, ustawienia (livepart_config.json - strategie, stawka, limity,
    start/stop) i limity (dzienna strata, kupna dziennie, otwarte pozycje - lacznie dla wszystkich strategii).
    Wylaczona albo zatrzymana strategia nie kupuje, ale dokancza otwarte pozycje."""

    def __init__(self, d, a, get=None, alerts=None, executor=None):
        self.dir, self.a = d, a
        self.ex = executor or Executor.from_args(a, os.environ)
        self.mode = "NA ŻYWO" if self.ex.live else "NA SUCHO"
        self.get = get or CachedGet()
        self.alerts = alerts
        self.name = a.runner_name
        self.st_path = d / f"{self.name}_runner.json"
        self.st = {"buys": [], "started": int(time.time())}
        try:
            self.st.update(json.loads(self.st_path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass
        old = d / "livepart_state.json"  # stan sprzed wyboru strategii = gradpart p1
        new = d / "livepart-gradpart-p1_state.json"
        if self.name == "livepart" and old.exists() and not new.exists():
            os.replace(old, new)
        self.cfg = self.load_cfg()
        self.cfg_mtime = None
        self.active = set()
        self.bots = {}
        self.auto = {}
        for pid in LP.PROFILES:
            if (d / f"{self.bot_name(pid)}_state.json").exists():
                self.bot(pid)
        log(f"bot livepart: tryb {self.mode}" + (f" (powod: {self.ex.why_dry})" if not self.ex.live else f", portfel {self.ex.pubkey}"))

    def load_cfg(self):
        if self.a.static_profiles:  # usluga realpaper: stale ustawienia, bez strony
            return {**LP.DEFAULT, "profiles": self.a.static_profiles.split(","), "stake": self.a.stake, "pump_only": self.a.static_pump_only,
                    "max_open": 1000, "daily_loss_usd": 1e9, "max_buys_day": 100000, "updated_at": None}
        return LP.load(self.dir, self.a.max_stake, self.name)

    def bot_name(self, pid):
        return f"{self.name}-" + pid.replace(":", "-")

    def bot(self, pid):
        if pid not in self.bots:
            prof = LP.PROFILES[pid]
            a = copy.copy(self.a)
            for k, v in prof["args"].items():
                setattr(a, k, v)
            a.name, a.strategies, a.max_open = self.bot_name(pid), prof["strategy"], 1000  # limit otwartych - lacznie, w buy_block
            a.stake = self.cfg["stake"]
            a.pump_only = self.cfg.get("pump_only", True) or getattr(self.a, "force_pump_only", False)
            if getattr(self.a, "force_max_hold_min", 0):  # sprzedaz najpozniej po tylu minutach (wszystkie strategie, np. real2min)
                a.max_hold_h = min(a.max_hold_h or 1e9, self.a.force_max_hold_min / 60)
            if getattr(self.a, "force_grad_window", ""):  # okno wejscia po migracji dla wszystkich strategii (np. 10,30)
                a.min_grad_min, a.max_grad_min = (float(x) for x in self.a.force_grad_window.split(","))
            if prof.get("engine") == "v3":
                from tools.live_v3 import LiveV3Bot  # tu, nie na gorze - v3_bot importuje ten modul
                self.bots[pid] = LiveV3Bot(self.dir, a, get=self.get, alerts=self.alerts, executor=self.ex, runner=self, profile=pid,
                                           key=prof["strategy"])
                return self.bots[pid]
            self.bots[pid] = LiveBot(self.dir, a, get=self.get, alerts=self.alerts, executor=self.ex, runner=self, profile=pid)
        return self.bots[pid]

    def reload(self):
        p = LP.config_path(self.dir, self.name)
        try:
            st_ = p.stat()
            m = (st_.st_mtime_ns, st_.st_size, p.read_bytes())
        except OSError:
            m = None
        if m != self.cfg_mtime:
            self.cfg_mtime = m
            new = self.load_cfg()
            if {k: v for k, v in new.items() if k != "updated_at"} != {k: v for k, v in self.cfg.items() if k != "updated_at"}:
                log(f"[live] ustawienia: {new}")
            self.cfg = new
        self.active = set(self.active_profiles())
        for pid in self.active:
            self.bot(pid)
        for b in self.bots.values():
            b.a.stake = self.cfg["stake"]
            b.a.pump_only = self.cfg.get("pump_only", True) or getattr(self.a, "force_pump_only", False)

    def memory(self):
        """Czarna lista (tylko odczyt): wallet_memory.json Bota V3 + lista startowa + lista z serwera; odswiezana co 10 min."""
        if not getattr(self.a, "blacklist", 0):
            return None
        now = time.time()
        if now - getattr(self, "mem_ts", 0) >= 600:
            from tools.v3_bot import SEED, Memory
            m = Memory(self.dir / "wallet_memory.json", SEED)
            m.merge_seed(self.dir / "wallet_memory_seed_live.json")
            m.prune(now)
            self.mem, self.mem_ts = m, now
        return self.mem

    def active_profiles(self):
        """Wybrane strategie; przy 'auto' - najlepsza z symulacji realnej (co --auto-every-s), albo zadna (bot nie kupuje)."""
        if LP.AUTO not in self.cfg["profiles"]:
            return LP.active_ids(self.cfg)
        now = time.time()
        if now - self.auto.get("ts", 0) >= self.a.auto_every_s:
            try:
                sim = json.loads((self.dir / f"{self.a.auto_source}_summary.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                sim = {}
            rows = {}
            for s in sim.get("strategies") or []:
                if s.get("key") not in LP.PROFILES:
                    continue
                rows[s["key"]] = [(c.get("exit_ts", 0), c["live"]["pnl_usd"], (c.get("live") or {}).get("group") or group(c["mint"]))
                                  for c in s.get("closed") or [] if (c.get("live") or {}).get("pnl_usd") is not None]
            ranked, info = LP.auto_rank(rows, now, self.a.auto_window_h, self.a.auto_min_n, "pump" if self.cfg.get("pump_only", True) else None)
            pick = LP.auto_choose(ranked, self.auto.get("top2"), self.auto.get("pick"))
            if pick != self.auto.get("pick"):
                log(f"[live] auto: {pick or 'brak strategii z przewaga - nie kupuje'}")
            self.auto = {"ts": now, "pick": pick, "top2": ranked[:2], "info": info[:12]}
        return [self.auto["pick"]] if self.auto.get("pick") else []

    def all_closed(self):
        return [c for b in self.bots.values() for s in b.strats for c in s.st["closed"]]

    def open_count(self):
        return sum(1 for b in self.bots.values() for s in b.strats for p in s.st["open"] if (p.get("live") or {}).get("mode") == self.mode)

    def buys_since(self, t0):
        return count_buys(self.st["buys"], t0, self.mode)

    def pnl_since(self, t0):
        return sum(c["live"]["pnl_usd"] for c in self.all_closed()
                   if c.get("exit_ts", 0) >= t0 and (c.get("live") or {}).get("mode") == self.mode and c["live"].get("pnl_usd") is not None)

    def buy_block(self, b):
        now, c = time.time(), self.cfg
        if b.profile not in self.active:
            return NOT_SELECTED
        if not c["running"]:
            return "bot zatrzymany (STOP na stronie)"
        if (self.dir / f"{self.name}_STOP").exists():
            return f"wyłącznik awaryjny ({self.name}_STOP)"
        if -self.pnl_since(day_start(now)) >= c["daily_loss_usd"]:
            return f"dzienny limit straty ${c['daily_loss_usd']:g}"
        if self.buys_since(day_start(now)) >= c["max_buys_day"]:
            return f"limit {c['max_buys_day']} kupn dziennie"
        if self.open_count() >= c["max_open"]:
            return f"limit {c['max_open']} otwartych pozycji"
        if not self.ex.sol_usd():
            return "brak kursu SOL"
        if self.ex.live:
            bal = b.sol_balance()
            need = (c["stake"] / self.ex.sol_usd() + self.a.reserve_sol) * LAMPORTS
            if bal is None or bal < need:
                return f"za mało SOL w portfelu ({(bal or 0) / LAMPORTS:.4f} SOL)"
        return None

    def busy(self, b):
        return (b.profile in self.active or any(s.st["open"] for s in b.strats) or b.lv["retry"] or b.lv.get("pending") or getattr(b, "queue", None)
                or any((p.get("live") or {}).get("sim_sells") for s in b.strats for p in s.st["closed"][:100]))

    def maybe_reset(self):
        """Plik {name}_RESET (przycisk na stronie symulacji realnej): stare wyniki do archiwum/, start z czysta lista transakcji.
        Tylko symulacja (--static-profiles) - bot LIVE z prawdziwymi pozycjami nigdy nie kasuje stanu."""
        f = self.dir / f"{self.name}_RESET"
        if not f.exists():
            return
        f.unlink()
        if not self.a.static_profiles or self.ex.live:
            log(f"[{self.name}] reset pominiety - dozwolony tylko w symulacji")
            return
        arch = self.dir / "archive" / f"{self.name}-{time.strftime('%Y%m%d-%H%M%S')}"
        arch.mkdir(parents=True, exist_ok=True)
        for p in list(self.dir.glob(f"{self.name}-*_state.json")) + list(self.dir.glob(f"{self.name}-*_summary.json")) + \
                [self.dir / f"{self.name}_runner.json", self.dir / f"{self.name}_summary.json"]:
            if p.exists():
                os.replace(p, arch / p.name)
        self.bots = {}
        self.st = {"buys": [], "started": int(time.time())}
        log(f"[{self.name}] wyniki wyczyszczone - poprzednie w {arch}")

    def step(self):
        self.maybe_reset()
        self.reload()
        for pid, b in list(self.bots.items()):
            if not self.busy(b):
                continue
            try:
                b.step()
            except Exception as e:  # noqa: BLE001
                log(f"[live] {pid}: blad cyklu: {type(e).__name__}: {e}")
        self.save()

    def save(self):
        now = time.time()
        p = self.st_path
        p.with_suffix(".tmp").write_text(json.dumps(self.st), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)
        strategies, watch, seen = [], [], set()
        bal = None
        for pid in LP.PROFILES:
            b = self.bots.get(pid)
            if not b:
                continue
            s = b.strats[0]
            done = [c["live"]["pnl_usd"] for c in s.st["closed"]
                    if (c.get("live") or {}).get("mode") == self.mode and c["live"].get("pnl_usd") is not None]
            if pid in self.active:
                for w in getattr(b, "watch", None) or []:
                    if w["mint"] not in seen:
                        seen.add(w["mint"])
                        watch.append(w)
            if pid in self.active or s.st["open"] or s.st["closed"]:
                by = {}
                for c in s.st["closed"]:
                    lv = c.get("live") or {}
                    if lv.get("mode") == self.mode and lv.get("pnl_usd") is not None and not lv.get("cancelled"):
                        g = by.setdefault(lv.get("group") or group(c["mint"]), {"pnl_usd": 0.0, "closed": 0, "wins": 0})
                        g["pnl_usd"] = round(g["pnl_usd"] + lv["pnl_usd"], 2)
                        g["closed"] += 1
                        g["wins"] += lv["pnl_usd"] > 0
                sol_usd = self.ex.sol_usd()
                opn = [v for v in (open_value_usd(p, sol_usd) for p in s.st["open"] if (p.get("live") or {}).get("mode") == self.mode) if v is not None]
                strategies.append({**s.summary(), "key": pid, "name": LP.PROFILES[pid]["label"], "active": pid in self.active,
                                   "live_stats": {"pnl_usd": round(sum(done), 2), "closed": len(done), "wins": sum(1 for x in done if x > 0),
                                                  "open_pnl_usd": round(sum(opn), 2), "open": len(opn),
                                                  "equity_usd": round(sum(done) + sum(opn), 2), "by_group": by}})
            if self.ex.live and bal is None:
                bal = b.sol_balance()
        closed = [c for c in self.all_closed() if (c.get("live") or {}).get("mode") == self.mode and c["live"].get("pnl_usd") is not None]
        failed = sorted((f for b in self.bots.values() for f in b.lv["failed"]), key=lambda f: -f["ts"])[:20]
        retry = [r for b in self.bots.values() for r in b.lv["retry"]]
        c = self.cfg
        any_bot = next(iter(self.bots.values()), None)
        summ = {"updated_at_ms": int(now * 1000), "mode": self.mode, "started": self.st["started"], "bot": self.name, "net": net_stats.snapshot(),
                "title": "Bot LIVE — świeże PumpSwap" if self.name == "livepart" else "Symulacja realna — świeże PumpSwap",
                "sim": {"latency_s": self.a.sim_latency_s, "fee_sol": self.a.sim_fee_lamports / LAMPORTS, "quote_prices": self.a.quote_prices,
                        "static": bool(self.a.static_profiles)},
                "entry_rule": (f"wszystkie {len(LP.PROFILES)} strategii" if LP.ALL in c["profiles"] else
                               ("AUTO: " + (LP.PROFILES[self.auto["pick"]]["label"] if self.auto.get("pick") else "żadna strategia nie ma teraz przewagi - bot nie kupuje"))
                               if LP.AUTO in c["profiles"] else "wybrana strategia: " + ", ".join(LP.PROFILES[x]["label"] for x in c["profiles"]))
                + (" • tylko monety pump.fun" if c.get("pump_only", True) else " • monety pump.fun i z innych launchpadów"),
                "watch": watch, "res": "1m", "interval_s": self.a.interval, "price_sources": dict(any_bot.src) if any_bot else {},
                "strategies": strategies, "config": c, "limits": {k: list(v) for k, v in LP.LIMITS.items()}, "max_stake": self.a.max_stake,
                "profiles": [{"id": k, "label": v["label"]} for k, v in LP.PROFILES.items()], "auto": self.auto,
                "live": {"mode": self.mode, "why_dry": None if self.ex.live else self.ex.why_dry, "wallet": self.ex.pubkey,
                         "sol_balance": None if bal is None else bal / LAMPORTS, "sol_usd": self.ex.sol_usd(), "stake_usd": c["stake"],
                         "running": c["running"], "stop": (self.dir / f"{self.name}_STOP").exists(), "daily_loss_usd": c["daily_loss_usd"],
                         "pump_only": c.get("pump_only", True),
                         "max_buys_day": c["max_buys_day"], "max_open": c["max_open"], "open": self.open_count(),
                         "buys_today": self.buys_since(day_start(now)),
                         "pnl_today_usd": round(self.pnl_since(day_start(now)), 2),
                         "pending": [x for b in self.bots.values() for x in b.lv.get("pending") or []],
                         "pnl_total_usd": round(sum(x["live"]["pnl_usd"] for x in closed), 2), "closed": len(closed),
                         "open_pnl_usd": round(sum(x["live_stats"]["open_pnl_usd"] for x in strategies), 2),
                         "equity_usd": round(sum(x["live"]["pnl_usd"] for x in closed) + sum(x["live_stats"]["open_pnl_usd"] for x in strategies), 2),
                         "wins": sum(1 for x in closed if x["live"]["pnl_usd"] > 0), "blocked": sum(b.lv["blocked"] for b in self.bots.values()),
                         "retry": retry, "failed": failed, "slippage_bps": self.a.slippage_bps,
                         "max_entry_gap": c["max_entry_gap"], "max_impact": c["max_impact"]}}
        p = self.dir / f"{self.name}_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps(summ), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                log(f"blad cyklu bota livepart: {type(e).__name__}: {e}")
            time.sleep(self.a.interval)


def parser():
    ap = grad_parser()
    ap.set_defaults(name="livepart", strategies="p1", max_hold_h=1.0, stake=5.0, max_open=3, cost=0.0, fast_migrations=True)  # koszty sa w wycenach i oplatach
    ap.add_argument("--live", action="store_true", help="prawdziwe transakcje (wymaga tez LIVE_TRADING=YES i --keypair)")
    ap.add_argument("--keypair", default="/data/keys/livepart.json", help="plik klucza portfela (Solana CLI, tablica JSON 64 bajtow)")
    ap.add_argument("--rpc-url", default=os.environ.get("SOLANA_RPC") or "https://api.mainnet-beta.solana.com")
    ap.add_argument("--jup-url", default=os.environ.get("JUP_SWAP_URL") or "https://lite-api.jup.ag/swap/v1")
    ap.add_argument("--jup-price-url", default="https://lite-api.jup.ag/price/v3")
    ap.add_argument("--slippage-bps", type=int, default=1000, help="maks. poslizg transakcji (1000 = 10%%)")
    ap.add_argument("--jito-tip-lamports", type=int, default=100000,
                    help="napiwek Jito (100000 = 0.0001 SOL): transakcja wysylana tez do silnika blokow Jito - szybsze wejscie (0 = bez)")
    ap.add_argument("--jito-url", default="https://mainnet.block-engine.jito.wtf/api/v1/transactions")
    ap.add_argument("--max-priority-lamports", type=int, default=300000, help="maks. oplata priorytetowa (300000 = 0.0003 SOL)")
    ap.add_argument("--confirm-timeout-s", type=float, default=20.0, help="tyle czekamy na potwierdzenie; potem sprawdzamy w tle")
    ap.add_argument("--rpc-timeout-s", type=float, default=6.0, help="limit czasu jednego zapytania do wezla Solany")
    ap.add_argument("--pending-max-s", type=float, default=120.0,
                    help="po tylu s bez potwierdzenia o transakcji decyduje saldo tokena w portfelu")
    ap.add_argument("--daily-loss-usd", type=float, default=15.0, help="po takiej stracie w ciagu dnia (UTC) bot przestaje kupowac")
    ap.add_argument("--max-buys-day", type=int, default=30)
    ap.add_argument("--reserve-sol", type=float, default=0.03, help="SOL zostawiany na oplaty i kaucje kont")
    ap.add_argument("--max-impact", type=float, default=0.10, help="nie kupujemy, gdy wplyw transakcji na cene > tyle (0.10 = 10%%)")
    ap.add_argument("--max-entry-gap", type=float, default=0.10,
                    help="nie kupujemy, gdy cena z wyceny jest wyzsza od ceny bota o wiecej niz tyle (0.10 = 10%%)")
    ap.add_argument("--max-sell-impact", type=float, default=0.50, help="sprzedaz z wiekszym wplywem na cene jest ponawiana pozniej")
    ap.add_argument("--auto-source", default="realpaper", help="symulacja, z ktorej 'auto' wybiera strategie")
    ap.add_argument("--auto-every-s", type=float, default=3600.0)
    ap.add_argument("--auto-window-h", type=float, default=6.0)
    ap.add_argument("--auto-min-n", type=int, default=30)
    ap.add_argument("--blacklist", type=int, default=0, help="1 = odrzucaj monety z portfelami z czarnej listy (Bot V3)")
    ap.add_argument("--runner-name", default="livepart", help="prefiks plikow uslugi (realpaper - symulacja wszystkich strategii)")
    ap.add_argument("--static-profiles", default="", help="stale strategie zamiast ustawien ze strony, np. all (usluga realpaper)")
    ap.add_argument("--static-pump-only", action="store_true", help="z --static-profiles: tylko monety pump.fun")
    ap.add_argument("--quote-prices", type=int, default=1, help="1 = decyzje od realnej ceny kupna i realnych wycen sprzedazy (Jupiter)")
    ap.add_argument("--quote-every-s", type=float, default=4.0, help="co ile s wycena sprzedazy trzymanej monety spoza pump.fun")
    ap.add_argument("--pump-quote-every-s", type=float, default=15.0,
                    help="monety pump.fun: cena ze strumienia co ~1 s, wycena Jupitera (korekta do realnej ceny sprzedazy) co tyle s")
    ap.add_argument("--sim-latency-s", type=float, default=5.0, help="symulacja: opoznienie wykonania transakcji (s)")
    ap.add_argument("--sim-fee-lamports", type=int, default=110000, help="symulacja: oplata sieci + napiwek Jito za transakcje (0.00011 SOL)")
    ap.add_argument("--min-pool-sol", type=float, default=10.0, help="monety spoza pump.fun: min. SOL w puli przy kupnie (0 = bez)")
    ap.add_argument("--liq-drop-exit", type=float, default=0.40,
                    help="monety spoza pump.fun: sprzedaz calosci, gdy SOL w puli spadnie o tyle od maksimum w trakcie pozycji (0 = bez)")
    ap.add_argument("--force-grad-window", default="", help="MIN,MAX: wszystkie strategie kupuja tylko MIN-MAX minut po migracji (np. 10,30)")
    ap.add_argument("--force-max-hold-min", type=float, default=0.0,
                    help="wszystkie strategie sprzedaja najpozniej po tylu minutach (np. 2 - symulacja real2min)")
    ap.add_argument("--force-pump-only", action="store_true",
                    help="tylko monety pump.fun (bez Meteory i innych launchpadow) niezaleznie od ustawien na stronie (symulacja realpump)")
    ap.add_argument("--dump-exit-t2", action="store_true",
                    help="wyjscie przed zrzutem T2: >= 3 z 10 najwiekszych kupujacych sprzed wejscia sprzedaje w 15 s (wszystkie strategie)")
    ap.add_argument("--dump-check-s", type=float, default=6.0, help="co ile s sprawdzamy zrzut T2 dla otwartej pozycji")
    ap.add_argument("--max-stake", type=float, default=float(os.environ.get("LIVE_MAX_STAKE") or 20),
                    help="najwyzsza stawka mozliwa do ustawienia na stronie (USD)")
    ap.add_argument("--retry-every-s", type=float, default=15.0, help="co ile s ponawiamy nieudana sprzedaz")
    ap.add_argument("--dead-tries", type=int, default=20, help="po tylu nieudanych probach sprzedazy martwa moneta jest odpisywana")
    ap.add_argument("--dead-impact", type=float, default=0.5, help="wplyw na cene (ulamek), od ktorego odrzucona sprzedaz liczy sie jako martwa moneta")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    LiveRunner(d, a).run()


if __name__ == "__main__":
    main()
