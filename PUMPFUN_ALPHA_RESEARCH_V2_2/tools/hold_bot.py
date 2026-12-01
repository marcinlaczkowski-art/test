"""
Bot TRZYMA SIE (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji).

Strategia uzytkownika:
  * wejscie: kazdy nowy sygnal TRZYMA SIE z radaru (radar_summary.json), Solana i Elysium,
  * wyjscie: gdy pozycja daje >= --take-profit (domyslnie +10%) PO KOSZTACH,
  * spadek: pozycja jest trzymana (bez stop-lossa), az odrobi do progu zysku.
Opcjonalnie: ponowne wejscie po realizacji zysku, gdy cena spadnie o --reentry-drop od ceny wyjscia (domyslnie wylaczone),
oraz maksymalny czas trzymania --max-hold-h (domyslnie bez limitu).

Cena: ostatnia transakcja z pump.fun v3 (/trades/{chain}/{mint}?limit=1), co --interval s dla otwartych pozycji.
Koszt: --cost na strone (prowizja + priorytet + poslizg), wynik = cena_wyjscia/cena_wejscia * (1-koszt)/(1+koszt) - 1.
Wynik: holdbot_summary.json (dla /bot.html), stan holdbot_state.json, alerty alerts_holdbot.jsonl (+ Telegram, jesli ustawiony).

  python tools/hold_bot.py --dir paper_trading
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

PF = "https://frontend-api-v3.pump.fun"
SOL_CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
SIGNAL = "TRZYMA SIĘ"


def net_return(entry, price, cost):
    """Wynik pozycji po kosztach wejscia i wyjscia."""
    return price / entry * (1 - cost) / (1 + cost) - 1


def tp_price(entry, tp, cost):
    """Cena, przy ktorej wynik po kosztach = tp."""
    return entry * (1 + tp) * (1 + cost) / (1 - cost)


def latest_price(get, chain, mint):
    """Cena ostatniej transakcji (USD) i jej czas (s) albo (None, None)."""
    j = get(f"{PF}/trades/{chain}/{mint}?limit=1")
    tr = (j or {}).get("trades") if isinstance(j, dict) else None
    if not tr:
        return None, None
    try:
        return float(tr[0]["priceUsd"]), tr[0]["blockTimeMs"] / 1000
    except (KeyError, TypeError, ValueError):
        return None, None


def stats(closed, open_pos, stake):
    r = [p["result"] for p in closed]
    unreal = [p.get("unreal") for p in open_pos if p.get("unreal") is not None]
    hold_h = [(p["exit_ts"] - p["entry_ts"]) / 3600 for p in closed]
    return {"closed": len(r), "open": len(open_pos),
            "win_rate": round(sum(x > 0 for x in r) / len(r), 3) if r else None,
            "realized_usd": round(sum(x * stake for x in r), 2),
            "unrealized_usd": round(sum(x * stake for x in unreal), 2),
            "equity_usd": round(sum(x * stake for x in r) + sum(x * stake for x in unreal), 2),
            "capital_in_use_usd": round(len(open_pos) * stake, 2),
            "avg_closed": round(statistics.mean(r), 4) if r else None,
            "median_hold_h": round(statistics.median(hold_h), 2) if hold_h else None,
            "open_underwater": sum(1 for x in unreal if x < 0),
            "worst_open": round(min(unreal), 4) if unreal else None}


class HoldBot:
    def __init__(self, d, a, get=None, alerts=None):
        self.dir, self.a = d, a
        self.get = get or self.http_get
        self.alerts = alerts or Alerts(d / "alerts_holdbot.jsonl")
        self.state_path = d / "holdbot_state.json"
        self.st = {"open": [], "closed": [], "seen_events": [], "started": int(time.time())}
        if self.state_path.exists():
            try:
                self.st.update(json.loads(self.state_path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                pass
        self.last_call = 0.0

    def http_get(self, url):
        for a in range(3):
            w = 0.4 - (time.time() - self.last_call)
            if w > 0:
                time.sleep(w)
            self.last_call = time.time()
            try:
                req = urllib.request.Request(url, headers={"accept": "application/json", "User-Agent": "research-client"})
                return json.load(urllib.request.urlopen(req, timeout=20))
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    return None
                time.sleep(10 * (a + 1))
            except Exception:  # noqa: BLE001
                time.sleep(2)
        return None

    # --- wejscia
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

    def enter(self, mint, chain, symbol, why, reentry=False):
        if any(p["mint"] == mint for p in self.st["open"]):
            return None
        if len(self.st["open"]) >= self.a.max_open:
            log(f"limit otwartych pozycji ({self.a.max_open}) - pomijam {symbol or mint[:8]}")
            return None
        price, pts = latest_price(self.get, chain, mint)
        if not price or time.time() - pts > self.a.max_price_age_s:
            log(f"brak swiezej ceny dla {symbol or mint[:8]} - pomijam")
            return None
        p = {"mint": mint, "chain": chain, "symbol": symbol, "entry_ts": int(time.time()), "entry": price,
             "target": tp_price(price, self.a.take_profit, self.a.cost), "stake": self.a.stake, "last": price, "last_ts": int(time.time()),
             "max": price, "min": price, "unreal": net_return(price, price, self.a.cost), "reentry": reentry, "why": why}
        self.st["open"].append(p)
        self.alerts.send("BOT WEJSCIE", f"{symbol or mint[:8]}: kupno (papier) po {price:.6g} USD, cel +{self.a.take_profit:.0%} po kosztach "
                         f"przy {p['target']:.6g} USD{' (ponowne wejscie)' if reentry else ''}", mint=mint)
        return p

    # --- pozycje
    def update_positions(self):
        now = time.time()
        for p in list(self.st["open"]):
            price, pts = latest_price(self.get, p["chain"], p["mint"])
            if not price:
                continue
            p.update(last=price, last_ts=int(pts), max=max(p["max"], price), min=min(p["min"], price),
                     unreal=net_return(p["entry"], price, self.a.cost))
            hit_tp = price >= p["target"]
            timeout = self.a.max_hold_h and now - p["entry_ts"] >= self.a.max_hold_h * 3600
            if hit_tp or timeout:
                self.close(p, price, "cel +%d%%" % round(self.a.take_profit * 100) if hit_tp else "limit czasu")

    def close(self, p, price, reason):
        self.st["open"].remove(p)
        c = {**p, "exit_ts": int(time.time()), "exit": price, "result": net_return(p["entry"], price, self.a.cost), "reason": reason}
        self.st["closed"] = ([c] + self.st["closed"])[:2000]
        self.alerts.send("BOT WYJSCIE", f"{p.get('symbol') or p['mint'][:8]}: sprzedaz (papier) po {price:.6g} USD, wynik {c['result']:+.1%} "
                         f"po {(c['exit_ts'] - p['entry_ts']) / 3600:.1f} h ({reason})", mint=p["mint"], result=c["result"])

    def reentries(self):
        """Po realizacji zysku: ponowne wejscie, gdy cena spadnie o reentry_drop od ceny wyjscia (do 24 h po wyjsciu)."""
        if not self.a.reentry_drop:
            return
        now = time.time()
        done = set()
        for c in self.st["closed"]:
            if c["mint"] in done or now - c["exit_ts"] > 24 * 3600 or c.get("reason", "").startswith("limit"):
                continue
            done.add(c["mint"])
            if any(p["mint"] == c["mint"] for p in self.st["open"]):
                continue
            price, _ = latest_price(self.get, c["chain"], c["mint"])
            if price and price <= c["exit"] * (1 - self.a.reentry_drop):
                self.enter(c["mint"], c["chain"], c.get("symbol"), f"ponowne wejscie: {self.a.reentry_drop:.0%} ponizej ceny wyjscia", True)

    # --- zapis
    def save(self):
        self.state_path.with_suffix(".tmp").write_text(json.dumps(self.st), encoding="utf-8")
        os.replace(self.state_path.with_suffix(".tmp"), self.state_path)
        a = self.a
        summ = {"updated_at_ms": int(time.time() * 1000), "mode": "PAPIER",
                "rules": {"take_profit": a.take_profit, "cost_per_side": a.cost, "stake_usd": a.stake, "stop_loss": None,
                          "max_hold_h": a.max_hold_h or None, "reentry_drop": a.reentry_drop or None, "max_open": a.max_open},
                "stats": stats(self.st["closed"], self.st["open"], a.stake), "started": self.st["started"],
                "open": sorted(self.st["open"], key=lambda p: p.get("unreal") or 0), "closed": self.st["closed"][:200]}
        p = self.dir / "holdbot_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps(summ), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)

    def step(self):
        for e in self.new_signals():
            self.enter(e["mint"], e.get("chain") or SOL_CHAIN, e.get("symbol"), e.get("reason"))
        self.update_positions()
        self.reentries()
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
    ap.add_argument("--take-profit", type=float, default=0.10, help="zysk po kosztach, przy ktorym sprzedajemy")
    ap.add_argument("--cost", type=float, default=0.03, help="koszt na strone (prowizja + priorytet + poslizg)")
    ap.add_argument("--stake", type=float, default=10.0, help="stawka na pozycje (USD, papier)")
    ap.add_argument("--max-open", type=int, default=50)
    ap.add_argument("--max-hold-h", type=float, default=0.0, help="0 = bez limitu (trzymamy przy spadku)")
    ap.add_argument("--reentry-drop", type=float, default=0.0, help="np. 0.1 = ponowne wejscie po spadku 10%% od ceny wyjscia")
    ap.add_argument("--interval", type=float, default=20.0)
    ap.add_argument("--max-signal-age-s", type=int, default=900)
    ap.add_argument("--max-price-age-s", type=int, default=1800)
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota TRZYMA SIE (PAPIER): cel +{a.take_profit:.0%} po kosztach, koszt {a.cost:.0%}/strone, bez stop-lossa")
    HoldBot(d, a).run()


if __name__ == "__main__":
    main()
