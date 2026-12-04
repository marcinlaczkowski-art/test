"""
Bot TRZYMA SIE (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji).

Kilka strategii gra rownolegle na tych samych sygnalach (osobne pozycje i wyniki, wspolne ceny):
  v0  "+10% i koniec"           - sprzedaz przy +10% po kosztach, bez ponownych wejsc (pierwotna strategia),
  v1  "+10% i ponowne wejscia"  - jak v0, a po sprzedazy ponowne wejscie w ten sam token, gdy trend znow rosnie,
  v3  "ruchomy cel"             - po osiagnieciu +10% nie sprzedaje od razu: sprzedaje, gdy cena spadnie o 10% od szczytu
                                  (ale nie nizej niz poziom +10%), potem ponowne wejscia jak w v1.
Wspolne zasady:
  * wejscie: kazdy nowy sygnal TRZYMA SIE z radaru (radar_summary.json), Solana i Elysium,
  * spadek: pozycja jest trzymana (bez stop-lossa), az odrobi do progu zysku,
  * ponowne wejscie (v1, v3): po kazdej sprzedazy (z zyskiem albo po limicie czasu), gdy trend tokena jest ROSNĄCY
    i nie przegrzany (tools/trend.py, swiece 5 min), najwyzej 24 h po sprzedazy. Nie czeka na cofniecie ceny
    i nie wymaga ceny powyzej pierwszego wejscia - lapie zarowno dalszy wzrost, jak i nowa fale po dolku.
Backtest 29.11-1.12.2026 (poprzednie zasady: wejscie po cofnieciu, ruchomy cel -25%): v0 -5,8%, v1 ok. -2,5%, v3 ok. +2,8%
na wejscie. Obecnych zasad ponownych wejsc nie testowano - porownanie na zywo.

Cena: ostatnia transakcja z pump.fun v3 (/trades/{chain}/{mint}?limit=1), co --interval s, raz na token na cykl.
Koszt: --cost na strone (prowizja + priorytet + poslizg), wynik = cena_wyjscia/cena_wejscia * (1-koszt)/(1+koszt) - 1.
Wynik: holdbot_summary.json (dla /bot.html), stan holdbot_state.json, alerty alerts_holdbot.jsonl (+ Telegram, jesli ustawiony).

  python tools/hold_bot.py --dir paper_trading [--strategies v0,v1,v3]
"""
import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.operator_tracker import Alerts, log  # noqa: E402
from tools import net_stats  # noqa: E402
from tools.trend import candles_to_bars, dip_rebound, is_rising, trend_features  # noqa: E402

PF = os.environ.get("PF_BASE") or "https://frontend-api-v3.pump.fun"  # PF_BASE: wspolny posrednik (tools/pf_proxy.py)
# Monety pump.fun bez koncowki 'pump' w adresie (od 3.12.2026, np. Gqnq57...ae7R): rozpoznawane po program/launchpad z list pump.fun
# albo po gieldzie pump_amm; zbior wypelniany przez boty w trakcie pracy (i z zapisanych pozycji).
PUMP_MINTS = set()


def is_pump(c):
    """Moneta pump.fun: koncowka 'pump' albo program / launchpad 'pump' (wpis z listy pump.fun). Zapamietuje mint."""
    m = str(c.get("mint") or "")
    ok = m.endswith("pump") or m in PUMP_MINTS or c.get("program") == "pump" or c.get("launchpad") == "pump"
    if ok and m:
        PUMP_MINTS.add(m)
    return ok
SOL_CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
SIGNAL = "TRZYMA SIĘ"
REENTRY_WINDOW_S = 24 * 3600
TREND_TTL_S = 60  # swiece odswiezamy najwyzej co minute (i nie czesciej niz trwa jedna swieca)
RES_SLOT = {"15s": 15, "30s": 30, "1m": 60, "5m": 300}  # rozdzielczosci swiec pump.fun v3 (5s nie istnieje)

STRATEGIES = {
    "v0": {"name": "+10% i koniec", "trail": 0.0, "reentry": False},
    "v1": {"name": "+10% i ponowne wejścia", "trail": 0.0, "reentry": True},
    "v3": {"name": "ruchomy cel i ponowne wejścia", "trail": 0.10, "reentry": True},
    # kopia holddip: ponowne wejscie dopiero na dolku po odbiciu (swiece 15 s), nie zaraz po sprzedazy
    "d1": {"name": "+10% i ponowne wejścia na dołku", "trail": 0.0, "reentry": "dip"},
    "d3": {"name": "ruchomy cel i ponowne wejścia na dołku", "trail": 0.10, "reentry": "dip"},
    # kopia holdpart: dluzsze trzymanie przy zysku - sprzedaz czesciami albo wyzszy cel
    "h1": {"name": "częściowo +10/+30/+60%, reszta chroniona na +10%", "trail": 0.0, "reentry": False,
           "partials": [[0.10, 1 / 3], [0.30, 1 / 3], [0.60, 1 / 3]], "protect": 0.10},
    "h2": {"name": "częściowo +10/+30/+60%, bez ochrony", "trail": 0.0, "reentry": False,
           "partials": [[0.10, 1 / 3], [0.30, 1 / 3], [0.60, 1 / 3]]},
    "h3": {"name": "+30% i koniec", "trail": 0.0, "reentry": False, "partials": [[0.30, 1.0]]},
}


def net_return(entry, price, cost):
    """Wynik pozycji po kosztach wejscia i wyjscia."""
    return price / entry * (1 - cost) / (1 + cost) - 1


def tp_price(entry, tp, cost):
    """Cena, przy ktorej wynik po kosztach = tp."""
    return entry * (1 + tp) * (1 + cost) / (1 - cost)


def latest_price(get, chain, mint):
    """Cena ostatniej transakcji z cena (USD) i jej czas (s) albo (None, None).
    Bierzemy kilka ostatnich transakcji: zdarzaja sie drobne transakcje na innych gieldach bez ceny (priceUsd = null) -
    gdy taka byla ostatnia, pozycja nie dostawala ceny i nie mogla zostac zamknieta (takze po limicie czasu)."""
    j = get(f"{PF}/trades/{chain}/{mint}?limit=10")
    for t in ((j or {}).get("trades") if isinstance(j, dict) else None) or []:
        try:
            price = float(t["priceUsd"])
        except (KeyError, TypeError, ValueError):
            continue
        if price > 0:
            return price, t["blockTimeMs"] / 1000
    return None, None


def stats(closed, open_pos, stake):
    r = [p["result"] for p in closed]
    unreal = [p.get("unreal") for p in open_pos if p.get("unreal") is not None]
    hold_h = [(p["exit_ts"] - p["entry_ts"]) / 3600 for p in closed]
    entries = len(closed) + len(open_pos)
    equity = sum(x * stake for x in r) + sum(x * stake for x in unreal)
    return {"closed": len(r), "open": len(open_pos), "entries": entries,
            "reentries": sum(1 for p in [*closed, *open_pos] if p.get("reentry")),
            "win_rate": round(sum(x > 0 for x in r) / len(r), 3) if r else None,
            "realized_usd": round(sum(x * stake for x in r), 2),
            "unrealized_usd": round(sum(x * stake for x in unreal), 2),
            "equity_usd": round(equity, 2),
            "per_entry": round(equity / (stake * entries), 4) if entries else None,
            "capital_in_use_usd": round(len(open_pos) * stake, 2),
            "avg_closed": round(statistics.mean(r), 4) if r else None,
            "median_hold_h": round(statistics.median(hold_h), 2) if hold_h else None,
            "open_underwater": sum(1 for x in unreal if x < 0),
            "worst_open": round(min(unreal), 4) if unreal else None}


class Strategy:
    """Jedna strategia: wlasne pozycje, wlasne zamkniecia, wlasne ceny pierwszego wejscia."""

    def __init__(self, key, cfg, a, st, price, alerts, trend=None, bars=None):
        self.key, self.name, self.a = key, cfg["name"], a
        self.trail, self.reentry = cfg["trail"], cfg.get("reentry", False)
        self.confirm_s = cfg.get("confirm_s", 0)
        self.stop = cfg.get("stop", 0.0)
        # czesciowa realizacja zyskow (boty poppart, gradpart): [(poziom po kosztach, czesc pozycji), ...], ostatni = reszta;
        # protect > 0: po pierwszej realizacji reszta sprzedawana, gdy cena wroci do +protect po kosztach
        self.partials, self.protect = cfg.get("partials"), cfg.get("protect", 0.0)  # >0: wymuszona sprzedaz, gdy cena spadnie o tyle ponizej ceny wejscia (bot popstop)  # >0: wejscie dopiero, gdy po tylu s cena nie jest nizsza niz przy sygnale
        self.trend, self.bars = trend, bars
        self.just_closed = set()  # sprzedane w tym cyklu - ponowne wejscie najwczesniej w nastepnym
        self.st = st
        for k, v in (("open", []), ("closed", []), ("first_entry", {}), ("pending", {}), ("skipped", 0)):
            st.setdefault(k, v)
        self.price, self.alerts = price, alerts

    def rules(self):
        a = self.a
        return {"take_profit": a.take_profit, "cost_per_side": a.cost, "stake_usd": a.stake, "stop_loss": self.stop or None,
                "trail": self.trail or None, "reentry": ("dip" if self.reentry == "dip" else "trend") if self.reentry else None,
                "reentry_window_h": (a.dip_window_h if self.reentry == "dip" else REENTRY_WINDOW_S // 3600) if self.reentry else None,
                **({"dip": a.dip, "rebound": a.rebound, "res": getattr(a, "res", None)} if self.reentry == "dip" else {}),
                "max_hold_h": a.max_hold_h or None, "max_open": a.max_open, "confirm_s": self.confirm_s or None,
                "partials": self.partials or None, "protect": self.protect or None}

    def say(self, kind, text, **kw):
        self.alerts.send(kind, f"[{self.name}] {text}", strategy=self.key, **kw)

    def enter(self, mint, chain, symbol, why, reentry=False, confirmed=False):
        if any(p["mint"] == mint for p in self.st["open"]):
            return None
        if self.confirm_s and not reentry and not confirmed:
            if mint not in self.st["pending"]:
                price, pts = self.price(chain, mint)
                if price and time.time() - pts <= self.a.max_price_age_s:
                    self.st["pending"][mint] = {"price": price, "ts": time.time(), "chain": chain, "symbol": symbol, "why": why}
            return None
        if len(self.st["open"]) >= self.a.max_open:
            log(f"[{self.key}] limit otwartych pozycji ({self.a.max_open}) - pomijam {symbol or mint[:8]}")
            return None
        price, pts = self.price(chain, mint)
        if not price or time.time() - pts > self.a.max_price_age_s:
            log(f"[{self.key}] brak swiezej ceny dla {symbol or mint[:8]} - pomijam")
            return None
        now = int(time.time())
        if not reentry:
            self.st["first_entry"][mint] = price  # nowa seria wejsc w ten token zaczyna sie od sygnalu
        p = {"mint": mint, "chain": chain, "symbol": symbol, "entry_ts": now, "entry": price,
             "target": tp_price(price, self.partials[0][0] if self.partials else self.a.take_profit, self.a.cost), "stake": self.a.stake, "last": price, "last_ts": now,
             "max": price, "min": price, "unreal": net_return(price, price, self.a.cost), "tp_hit": False,
             "reentry": reentry, "why": why, **({"parts_left": 1.0, "realized": 0.0, "levels_done": 0} if self.partials else {})}
        self.st["open"].append(p)
        self.say("BOT WEJSCIE", f"{symbol or mint[:8]}: kupno (papier) po {price:.6g} USD, cel +{(self.partials[0][0] if self.partials else self.a.take_profit):.0%} po kosztach "
                 f"przy {p['target']:.6g} USD{' (ponowne wejscie)' if reentry else ''}", mint=mint)
        return p

    def check_pending(self):
        """Sygnaly czekajace na potwierdzenie: po confirm_s s kupujemy, gdy cena >= cena przy sygnale; inaczej pomijamy."""
        now = time.time()
        for mint, q in list(self.st["pending"].items()):
            if now - q["ts"] < self.confirm_s:
                continue
            del self.st["pending"][mint]
            price, _ = self.price(q["chain"], mint)
            if price and price >= q["price"]:
                self.enter(mint, q["chain"], q.get("symbol"), f"{q.get('why')} • potwierdzone po {self.confirm_s} s: {price / q['price'] - 1:+.1%}",
                           confirmed=True)
            else:
                self.st["skipped"] += 1
                log(f"[{self.key}] {q.get('symbol') or mint[:8]}: brak potwierdzenia (cena "
                    f"{(price / q['price'] - 1) if price else float('nan'):+.1%} po {self.confirm_s} s) - nie kupuje")

    def exit_price(self, p):
        """Poziom, ponizej ktorego sprzedajemy (ruchomy cel) albo None."""
        if not (self.trail and p.get("tp_hit")):
            return None
        return max(p["target"], p["max"] * (1 - self.trail))

    def update_positions(self):
        now = time.time()
        self.just_closed = set()
        for p in list(self.st["open"]):
            price, pts = self.price(p["chain"], p["mint"])
            if not price:
                if self.a.max_hold_h and now - p["entry_ts"] >= self.a.max_hold_h * 3600:
                    self.close(p, p["last"], "limit czasu (brak nowej ceny - ostatnia znana)")
                continue
            p.update(last=price, last_ts=int(pts), max=max(p["max"], price), min=min(p["min"], price),
                     unreal=net_return(p["entry"], price, self.a.cost))
            timeout = self.a.max_hold_h and now - p["entry_ts"] >= self.a.max_hold_h * 3600
            if self.stop and price <= p["entry"] * (1 - self.stop):
                self.close(p, price, f"stop-loss -{self.stop:.0%}")
                continue
            if self.partials:
                self.update_partials(p, price, timeout)
                continue
            if not self.trail:
                if price >= p["target"]:
                    self.close(p, price, "cel +%d%%" % round(self.a.take_profit * 100))
                elif timeout:
                    self.close(p, price, "limit czasu")
                continue
            if price >= p["target"] and not p.get("tp_hit"):
                p["tp_hit"] = True
                log(f"[{self.key}] {p.get('symbol') or p['mint'][:8]}: +{self.a.take_profit:.0%} osiagniete - ruchomy cel")
            stop = self.exit_price(p)
            p["stop"] = stop
            if stop is not None and price <= stop:
                self.close(p, price, f"ruchomy cel (-{self.trail:.0%} od szczytu)")
            elif timeout:
                self.close(p, price, "limit czasu")

    def update_partials(self, p, price, timeout):
        """Czesciowa realizacja: kolejne poziomy sprzedaja swoja czesc; ostatni poziom sprzedaje reszte."""
        e, n = p["entry"], len(self.partials)
        while p["levels_done"] < n:
            lvl, frac = self.partials[p["levels_done"]]
            if price < tp_price(e, lvl, self.a.cost):
                break
            sell = p["parts_left"] if p["levels_done"] == n - 1 else min(frac, p["parts_left"])
            p["realized"] += sell * net_return(e, price, self.a.cost)
            p["parts_left"] = round(p["parts_left"] - sell, 9)
            p["levels_done"] += 1
            self.say("BOT CZESC", f"{p.get('symbol') or p['mint'][:8]}: sprzedaz {sell:.0%} pozycji (papier) po {price:.6g} USD "
                     f"(poziom +{lvl:.0%}, {net_return(e, price, self.a.cost):+.1%})", mint=p["mint"])
        if p["parts_left"] <= 1e-9:
            self.close(p, price, f"cel +{self.partials[-1][0]:.0%} - całość sprzedana")
            return
        p["target"] = tp_price(e, self.partials[p["levels_done"]][0], self.a.cost)
        p["unreal"] = p["realized"] + p["parts_left"] * net_return(e, price, self.a.cost)
        if self.protect and p["levels_done"] and price <= tp_price(e, self.protect, self.a.cost):
            self.close(p, price, f"ochrona reszty (+{self.protect:.0%}) po {p['levels_done']}. realizacji")
        elif timeout:
            self.close(p, price, "limit czasu" + (f" (po {p['levels_done']}. realizacji)" if p["levels_done"] else ""))

    def close(self, p, price, reason):
        self.st["open"].remove(p)
        self.just_closed.add(p["mint"])
        result = p.get("realized", 0.0) + p.get("parts_left", 1.0) * net_return(p["entry"], price, self.a.cost)
        c = {**p, "exit_ts": int(time.time()), "exit": price, "result": result, "reason": reason}
        self.st["closed"] = ([c] + self.st["closed"])[:2000]
        self.say("BOT WYJSCIE", f"{p.get('symbol') or p['mint'][:8]}: sprzedaz (papier) po {price:.6g} USD, wynik {c['result']:+.1%} "
                 f"po {(c['exit_ts'] - p['entry_ts']) / 3600:.1f} h ({reason})", mint=p["mint"], result=c["result"])

    def reentries(self):
        """Po sprzedazy (dowolny wynik) ponowne wejscie (do 24 h po wyjsciu):
        reentry=True - gdy trend tokena jest ROSNĄCY i nie przegrzany,
        reentry="dip" - na dolku: spadek >= --dip od szczytu i odbicie >= --rebound (swiece --res, kopia holddip; do --dip-window-h)."""
        if not (self.reentry and self.trend):
            return
        dip_mode = self.reentry == "dip"
        window = self.a.dip_window_h * 3600 if dip_mode else REENTRY_WINDOW_S
        now = time.time()
        done = set()
        for c in self.st["closed"]:  # najnowsze najpierw - liczy sie ostatnie zamkniecie danego tokena
            if c["mint"] in done:
                continue
            done.add(c["mint"])
            if now - c["exit_ts"] > window or c["mint"] in self.just_closed or any(p["mint"] == c["mint"] for p in self.st["open"]):
                continue
            if dip_mode:
                b = self.bars(c["chain"], c["mint"]) if self.bars else None
                r = dip_rebound(b, self.a.dip, self.a.rebound) if b else None
                if r and r["ok"]:
                    self.enter(c["mint"], c["chain"], c.get("symbol"),
                               f"ponowne wejscie na dolku: spadek {r['drop']:.0%} od szczytu, odbicie {r['up']:+.0%}", True)
                continue
            f = self.trend(c["chain"], c["mint"])
            if is_rising(f):
                self.enter(c["mint"], c["chain"], c.get("symbol"), f"ponowne wejscie: trend {f['label']} {f['score']}/6", True)

    def summary(self):
        t = stats(self.st["closed"], self.st["open"], self.a.stake)
        if self.confirm_s:
            t.update(skipped=self.st["skipped"], pending=len(self.st["pending"]))
        return {"key": self.key, "name": self.name, "rules": self.rules(), "stats": t,
                "open": sorted(self.st["open"], key=lambda p: p.get("unreal") or 0), "closed": self.st["closed"][:200]}


class HoldBot:
    NAME = "holdbot"  # prefiks plikow: {NAME}_state.json, {NAME}_summary.json, alerts_{NAME}.jsonl
    TITLE = "Bot TRZYMA SIĘ"
    ENTRY_RULE = "każdy nowy sygnał TRZYMA SIĘ z radaru"
    STRATS = STRATEGIES
    STRATEGY_CLS = Strategy  # bot livepart: strategia z wykonaniem transakcji

    def __init__(self, d, a, get=None, alerts=None):
        self.dir, self.a = d, a
        self.NAME = getattr(a, "name", None) or self.NAME  # druga instancja (np. popfast) - osobne pliki
        self.res = getattr(a, "res", None) or "5m"
        self.slot = RES_SLOT[self.res]
        self.get = get or self.http_get
        self.alerts = alerts or Alerts(d / f"alerts_{self.NAME}.jsonl")
        self.state_path = d / f"{self.NAME}_state.json"
        self.st = {"seen_events": [], "started": int(time.time()), "strategies": {}}
        if self.state_path.exists():
            try:
                self.st.update(json.loads(self.state_path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                pass
        self.st.setdefault("strategies", {})
        if "open" in self.st or "closed" in self.st:  # stan sprzed strategii -> v0
            old = {"open": self.st.pop("open", []), "closed": self.st.pop("closed", [])}
            self.st["strategies"].setdefault("v0", old)
        self.cache, self.bars_cache, self.trend_ttl = {}, {}, min(TREND_TTL_S, self.slot)
        self.stream, self.api_cache, self.src = {}, {}, {"stream": 0, "api": 0}
        keys = [k.strip() for k in a.strategies.split(",") if k.strip()]
        unknown = [k for k in keys if k not in self.STRATS]
        if unknown:
            raise SystemExit(f"nieznane strategie: {unknown}; dostepne: {list(self.STRATS)}")
        self.strats = [self.STRATEGY_CLS(k, self.STRATS[k], a, self.st["strategies"].setdefault(k, {}), self.price, self.alerts,
                                self.trend, self.bars) for k in keys]
        self.last_call = 0.0

    def http_get(self, url):
        for a in range(2):
            gap = 1.0 if time.time() < getattr(self, "slow_until", 0) else 0.4  # po odmowie 429 przez 60 s wieksze odstepy
            w = gap - (time.time() - self.last_call)
            if w > 0:
                time.sleep(w)
            self.last_call = time.time()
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

    def price(self, chain, mint):
        """Cena z pamieci podrecznej cyklu - jedno zrodlo na token, niezaleznie od liczby strategii.
        Z --use-stream najpierw strumien (tools/price_stream.py, co ~1 s, bez odpytywania), gdy dziala; inaczej API pump.fun,
        nie czesciej niz co --api-price-every s na token."""
        if mint not in self.cache:
            sp = self.stream.get(mint)
            if sp and sp.get("usd"):
                self.cache[mint] = (float(sp["usd"]), float(sp["ts"]))
                self.src["stream"] += 1
            else:
                hit = self.api_cache.get(mint)
                if hit and time.time() - hit[0] < self.a.api_price_every:
                    self.cache[mint] = hit[1]
                else:
                    r = latest_price(self.get, chain, mint)
                    self.api_cache[mint] = (time.time(), r)
                    self.cache[mint] = r
                    self.src["api"] += 1
        return self.cache[mint]

    def load_stream(self):
        """Ceny ze strumienia - tylko gdy plik byl odswiezony niedawno (strumien zyje)."""
        self.stream = {}
        if not getattr(self.a, "use_stream", False):
            return  # istniejace boty bez zmian - strumien tylko w osobnej kopii (popstream)
        try:
            s = json.loads((self.dir / "stream_prices.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if s.get("connected") and time.time() - s.get("updated_at_ms", 0) / 1000 <= self.a.stream_max_age_s:
            self.stream = s.get("prices") or {}

    def bars(self, chain, mint):
        """Swiece (self.res, domyslnie 5 min) z pump.fun v3 -> slupki (tools/trend.py); pamiec podreczna na trend_ttl."""
        now = time.time()
        hit = self.bars_cache.get(mint)
        if hit and now - hit[0] < self.trend_ttl:
            return hit[1]
        limit = min(300, max(60, 3600 // self.slot + 20))  # co najmniej godzina swiec (filtr ruchu ceny)
        j = self.get(f"{PF}/candles/{chain}/{mint}?res={self.res}&to={int(now * 1000)}&limit={limit}")
        candles = (j or {}).get("candles") if isinstance(j, dict) else j
        bars = None
        if isinstance(candles, list) and candles:
            try:
                bars = candles_to_bars(candles, self.slot)
            except (KeyError, TypeError, ValueError):
                bars = None
        self.bars_cache[mint] = (now, bars)
        return bars

    def trend(self, chain, mint):
        b = self.bars(chain, mint)
        return trend_features(b) if b else None

    def new_signals(self):
        try:
            s = json.loads((self.dir / "radar_summary.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        seen = set(self.st["seen_events"])
        out = []
        for e in s.get("events") or []:
            key = f"{e['mint']}:{e['ts']}"
            if e.get("type") != SIGNAL or key in seen:
                continue
            seen.add(key)
            if time.time() - e["ts"] <= self.a.max_signal_age_s:  # starych sygnalow (np. po restarcie) nie gonimy
                out.append(e)
        self.st["seen_events"] = list(seen)[-3000:]
        return out

    def save(self):
        self.state_path.with_suffix(".tmp").write_text(json.dumps(self.st), encoding="utf-8")
        os.replace(self.state_path.with_suffix(".tmp"), self.state_path)
        summ = {"updated_at_ms": int(time.time() * 1000), "mode": "PAPIER", "started": self.st["started"], "net": net_stats.snapshot(),
                "bot": self.NAME, "title": self.TITLE, "entry_rule": self.ENTRY_RULE, **self.extra_summary(),
                "price_sources": dict(self.src), "interval_s": self.a.interval,
                "strategies": [s.summary() for s in self.strats]}
        p = self.dir / f"{self.NAME}_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps(summ), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)

    def extra_summary(self):
        return {}

    def step(self):
        self.cache = {}
        self.load_stream()
        for e in self.new_signals():
            for s in self.strats:
                s.enter(e["mint"], e.get("chain") or SOL_CHAIN, e.get("symbol"), e.get("reason"))
        for s in self.strats:
            s.check_pending()
        for s in self.strats:
            s.update_positions()
        for s in self.strats:
            s.reentries()
        self.save()

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                log(f"blad cyklu bota: {type(e).__name__}: {e}")
            time.sleep(self.a.interval)


def parser():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("V2_2_PAPER_DIR", str(ROOT / "paper_trading")))
    ap.add_argument("--strategies", default="v0,v1,v3", help=f"lista strategii z: {', '.join(STRATEGIES)}")
    ap.add_argument("--name", default=None, help="prefiks plikow i nazwa na stronie (kopia bota, np. holddip)")
    ap.add_argument("--res", default="5m", choices=["15s", "30s", "1m", "5m"], help="swiece do oceny trendu / dolka")
    ap.add_argument("--dip", type=float, default=0.05, help="ponowne wejscie na dolku: min. spadek od szczytu")
    ap.add_argument("--rebound", type=float, default=0.02, help="ponowne wejscie na dolku: min. odbicie od dolka")
    ap.add_argument("--dip-window-h", type=float, default=6.0, help="ile godzin po sprzedazy szukamy dolka")
    ap.add_argument("--take-profit", type=float, default=0.10, help="zysk po kosztach, przy ktorym sprzedajemy (v3: od ktorego dziala ruchomy cel)")
    ap.add_argument("--cost", type=float, default=0.03, help="koszt na strone (prowizja + priorytet + poslizg)")
    ap.add_argument("--stake", type=float, default=10.0, help="stawka na pozycje (USD, papier)")
    ap.add_argument("--max-open", type=int, default=50, help="limit otwartych pozycji na strategie")
    ap.add_argument("--max-hold-h", type=float, default=0.0, help="0 = bez limitu (trzymamy przy spadku)")
    ap.add_argument("--interval", type=float, default=20.0)
    ap.add_argument("--max-signal-age-s", type=int, default=900)
    ap.add_argument("--max-price-age-s", type=int, default=1800)
    ap.add_argument("--use-stream", action="store_true", help="ceny ze strumienia (stream_prices.json), gdy zyje - tylko osobna kopia bota")
    ap.add_argument("--stream-max-age-s", type=float, default=10.0, help="strumien cen uznajemy za zywy, gdy plik mlodszy niz tyle s")
    ap.add_argument("--api-price-every", type=float, default=0.0, help="cena z API pump.fun najczesciej co tyle s na token (0 = co cykl)")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota TRZYMA SIE (PAPIER): strategie {a.strategies}, cel +{a.take_profit:.0%} po kosztach, koszt {a.cost:.0%}/strone, bez stop-lossa")
    HoldBot(d, a).run()


if __name__ == "__main__":
    main()
