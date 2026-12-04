"""
Radar wzrostow (READ-ONLY, tylko obserwacja, bez transakcji).

Wykrywa monety Solany, ktore wlasnie gwaltownie rosna - niezaleznie od launchpada (pump.fun, stonk.fun, bonk, ...):
  * PUMP PO STARCIE   - mlody token (< --young-h h) z kapitalizacja >= --pump-mc i szybkim wzrostem przy tlumie kupujacych
                        (np. geeg, SLOP),
  * WYBICIE MARTWEGO  - token starszy niz --dead-h h, ktory wczesniej prawie nie mial obrotu, a teraz mocno rosnie (np. zielone kolko,
                        Winston),
  * SKOK 5 MIN        - dowolny token: >= --jump-m5 % w 5 min przy duzym obrocie.

Niezawodnosc = wiele niezaleznych zrodel kandydatow + jedno szybkie zrodlo cen + kontrola zdrowia kazdego zrodla:
  kandydaci: launche pump.fun z forensics_summary.json (wszystkie, na zywo), GeckoTerminal trending (5 min i 1 h) i new_pools
             (nowe pule, np. graduacje z innych launchpadow i nowe pule starych tokenow), DexScreener boosty i profile (platna promocja),
             oraz pamiec tokenow, ktore kiedys mialy >= --proven-mc (kandydaci do wybudzenia, trzymani --keep-days dni);
  ceny:      DexScreener /tokens/v1 (30 tokenow na zapytanie), priorytety: gorace co 30 s, swieze co 60 s, reszta co 5 min;
  wiek:      najstarsza pula z DexScreener i GeckoTerminal (DexScreener nie zna niektorych pul launchpadow).

Kazde zdarzenie ma zapisany stan w chwili wykrycia i dalsze losy (MC po 5/15/60 min, maksimum, spadek), wiec skutecznosc detekcji
jest mierzona na biezaco (sekcja "skutecznosc" w radar_summary.json).

  python tools/radar.py --dir paper_trading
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

from tools.forensics_monitor import LAUNCH_DEXES, parse_ts, subject_token  # noqa: E402
from tools.holding import TAKEOFF_MC, assess, holding_signal, slots_from_candles  # noqa: E402
from tools.operator_tracker import Alerts, log  # noqa: E402

DS = "https://api.dexscreener.com"
PF = os.environ.get("PF_BASE") or "https://frontend-api-v3.pump.fun"  # PF_BASE: wspolny posrednik (tools/pf_proxy.py)
SOL_CHAIN = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
ELY_CHAIN = "eip155:99901"
ELY_API = "https://elysium.kinetiq.xyz/api"
ELY_LAUNCHER = "0xe0def4221b9840a610d4e7d55812a79a6431a8ec"
ELY_TOKEN_CREATED = "0x242096c9c73ff8e4f2521256ab8f117830e049ebbd04b1a8bff1cf6d1fb51ac3"
GECKO = "https://api.geckoterminal.com/api/v2"
EVENT_COOLDOWN_S = 6 * 3600


# ---------------------------------------------------------------- HTTP ze zdrowiem zrodel
class Http:
    def __init__(self):
        self.health = {}
        self.last = {}

    def get(self, src, url, min_gap):
        """GET JSON; min_gap = min. odstep miedzy zapytaniami do zrodla (s); 429 -> czekanie i ponowienie."""
        h = self.health.setdefault(src, {"ok": 0, "err": 0, "last_ok": None, "last_err": None, "last_err_msg": None})
        for attempt in range(4):
            w = min_gap - (time.time() - self.last.get(src, 0))
            if w > 0:
                time.sleep(w)
            self.last[src] = time.time()
            try:
                req = urllib.request.Request(url, headers={"accept": "application/json", "User-Agent": "research-client"})
                data = json.load(urllib.request.urlopen(req, timeout=20))
                h["ok"] += 1
                h["last_ok"] = int(time.time())
                return data
            except urllib.error.HTTPError as e:
                msg = f"HTTP {e.code}"
                if e.code == 429 and attempt < 3:
                    time.sleep(10 * (attempt + 1))
                    continue
            except Exception as e:  # noqa: BLE001
                msg = type(e).__name__
                if attempt < 1:
                    time.sleep(2)
                    continue
            h["err"] += 1
            h["last_err"], h["last_err_msg"] = int(time.time()), msg
            return None
        return None


# ---------------------------------------------------------------- czyste funkcje (testowane)
def abi_string(hexdata):
    """Dekoduje string zwrocony przez eth_call (np. symbol() tokena ERC-20) albo None."""
    try:
        h = hexdata[2:]
        n = int(h[64:128], 16)
        return bytes.fromhex(h[128:128 + 2 * n]).decode("utf-8", "replace").strip(chr(0)) or None
    except (TypeError, ValueError, IndexError):
        return None


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def snapshot(pair, now):
    """Stan tokena z glownej pary DexScreener."""
    tx, vol, pc = pair.get("txns") or {}, pair.get("volume") or {}, pair.get("priceChange") or {}
    return {"ts": int(now), "mc": f(pair.get("marketCap") or pair.get("fdv")), "liq": f((pair.get("liquidity") or {}).get("usd")),
            "price": f(pair.get("priceUsd")), "pc_m5": f(pc.get("m5")), "pc_h1": f(pc.get("h1")), "pc_h6": f(pc.get("h6")),
            "vol_m5": f(vol.get("m5")), "vol_h1": f(vol.get("h1")), "vol_h6": f(vol.get("h6")), "vol_h24": f(vol.get("h24")),
            "buys_m5": int(f((tx.get("m5") or {}).get("buys"))), "sells_m5": int(f((tx.get("m5") or {}).get("sells"))),
            "buys_h1": int(f((tx.get("h1") or {}).get("buys"))), "sells_h1": int(f((tx.get("h1") or {}).get("sells"))),
            "pair": pair.get("pairAddress"), "dex": pair.get("dexId"), "symbol": (pair.get("baseToken") or {}).get("symbol"),
            "pair_created": (pair.get("pairCreatedAt") or 0) / 1000}


def mc_ago(hist, now, seconds):
    """MC z naszej historii najblizej 'seconds' temu (nie mlodsza niz polowa okna) albo None."""
    best = None
    for ts, mc in hist:
        if now - ts >= seconds * 0.5 and (best is None or abs(now - ts - seconds) < abs(now - best[0] - seconds)):
            best = (ts, mc)
    return best[1] if best else None


def classify(s, age_h, dead_vol_h, hist, now, c):
    """Zdarzenia dla stanu s. age_h = wiek tokena (najstarsza znana pula), dead_vol_h = obrot/h przed ostatnia godzina.
    Zwraca liste (typ, powod)."""
    ev = []
    mc5 = mc_ago(hist, now, 300)
    growth5 = s["mc"] / mc5 - 1 if mc5 else None
    rising = s["pc_m5"] >= c["rise_m5"] or s["pc_h1"] >= c["rise_h1"] or (growth5 is not None and growth5 >= c["rise_m5"] / 100)
    crowd = s["buys_h1"] >= c["crowd_h1"] or s["buys_m5"] >= c["crowd_m5"]
    if age_h is not None and age_h >= c["dead_h"] and rising and s["vol_h1"] >= c["revival_vol_h1"] \
            and dead_vol_h is not None and dead_vol_h <= max(c["dead_vol_h"], 0.01 * s["vol_h1"]):
        ev.append(("WYBICIE MARTWEGO", f"token {age_h / 24:.1f} d, wczesniej ${dead_vol_h:.0f}/h obrotu, teraz ${s['vol_h1']:.0f} w 1 h, "
                                       f"+{s['pc_h1']:.0f}% w 1 h"))
    if age_h is not None and age_h < c["young_h"] and s["mc"] >= c["pump_mc"] and rising and crowd:
        ev.append(("PUMP PO STARCIE", f"token {age_h * 60:.0f} min, MC ${s['mc'] / 1000:.0f}k, {s['buys_h1']} zakupow w 1 h, "
                                      f"+{s['pc_h1']:.0f}% w 1 h"))
    if s["pc_m5"] >= c["jump_m5"] and s["vol_m5"] >= c["jump_vol_m5"]:
        ev.append(("SKOK 5 MIN", f"+{s['pc_m5']:.0f}% w 5 min przy obrocie ${s['vol_m5'] / 1000:.0f}k"))
    return ev


JUMP_WARNING = ("pogon za skokiem: w danych radaru po SKOKU 5 MIN mediana MC po 1 h to x0,36, "
                "a 65% tokenow traci polowe - to zwykle szczyt")


def signal(tok, s, ev):
    """Swiatlo dla zdarzenia: red / yel / grn + powody (na podstawie tego, co wiemy w tej chwili)."""
    red, yel = [], []
    if ev.get("type") == "SKOK 5 MIN":
        red.append(JUMP_WARNING)
    fr = tok.get("forensics") or {}
    if fr.get("score", 0) >= 6:
        red.append(f"ustawiony launch (forensics {fr['score']} pkt)")
    if fr.get("dispersal_recipients_n", 0) >= 3:
        red.append("rozsylanie tokenow z bundla na nowe adresy")
    if fr.get("bundle_pct", 0) >= 30:
        red.append(f"{fr['bundle_pct']:.0f}% wykupione w chwili powstania")
    mx = max(ev.get("max_mc") or 0, s["mc"])
    dd = 1 - s["mc"] / mx if mx else 0
    if dd >= 0.4:
        red.append(f"{dd * 100:.0f}% ponizej szczytu od wykrycia")
    elif dd >= 0.2:
        yel.append(f"{dd * 100:.0f}% ponizej szczytu od wykrycia")
    if s["sells_m5"] >= 2 * max(s["buys_m5"], 1) and s["pc_m5"] <= -15:
        red.append(f"wyprzedaz: {s['sells_m5']} sprzedazy vs {s['buys_m5']} zakupow w 5 min")
    elif s["sells_m5"] > s["buys_m5"]:
        yel.append("w ostatnich 5 min wiecej sprzedazy niz zakupow")
    if s["mc"] and s["liq"] < 0.03 * s["mc"]:
        red.append(f"bardzo plytka plynnosc (${s['liq'] / 1000:.1f}k przy MC ${s['mc'] / 1000:.0f}k)")
    elif s["mc"] and s["liq"] < 0.08 * s["mc"]:
        yel.append(f"plytka plynnosc (${s['liq'] / 1000:.1f}k)")
    if 0 < fr.get("bundle_pct", 0) < 30 and fr.get("bundle_pct", 0) >= 10:
        yel.append(f"{fr['bundle_pct']:.0f}% wykupione w chwili powstania")
    if tok.get("promo"):
        yel.append("platna promocja na DexScreener (" + ", ".join(sorted(tok["promo"])) + ")")
    if s["pc_h1"] >= 1000:
        yel.append(f"juz +{s['pc_h1']:.0f}% w 1 h - pozna faza ruchu")
    age = tok.get("age_h")
    if age is not None and age < 10 / 60:
        yel.append("token mlodszy niz 10 min")
    lvl = "red" if red else "yel" if yel else "grn"
    return lvl, (red or yel or ["nie znaleziono znanych pulapek (to nie znaczy, ze bedzie zysk)"])


def outcome_stats(events):
    """Skutecznosc: dla zdarzen starszych niz 60 min - ile dalej roslo, ile spadlo."""
    out = {}
    for typ in sorted({e["type"] for e in events}):
        done = [e for e in events if e["type"] == typ and e.get("mc_60") and e.get("mc0")]
        if not done:
            out[typ] = {"n": 0}
            continue
        r15 = [e["mc_15"] / e["mc0"] for e in done if e.get("mc_15")]
        r60 = [e["mc_60"] / e["mc0"] for e in done]
        mx = [e["max_mc"] / e["mc0"] for e in done if e.get("max_mc")]
        out[typ] = {"n": len(done), "med_15": round(statistics.median(r15), 3) if r15 else None,
                    "med_60": round(statistics.median(r60), 3),
                    "peak_ge_1_5": round(sum(x >= 1.5 for x in mx) / len(mx), 3) if mx else None,
                    "peak_ge_2": round(sum(x >= 2 for x in mx) / len(mx), 3) if mx else None,
                    "down_50_at_60": round(sum(x <= 0.5 for x in r60) / len(r60), 3)}
    return out


# ---------------------------------------------------------------- usluga
class Radar:
    def __init__(self, d, a, http=None, alerts=None):
        self.dir, self.a = d, a
        self.http = http or Http()
        self.alerts = alerts or Alerts(d / "alerts_radar.jsonl")
        self.state_path = d / "radar_state.json"
        self.st = {"tokens": {}, "events": [], "counts": {"polled": 0, "events": 0}, "hold": {}}
        if self.state_path.exists():
            try:
                self.st.update(json.loads(self.state_path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                pass
        self.st.setdefault("hold", {})
        self.due, self.ev_by_mint, self.dropped = {}, {}, {}
        self.gecko_budget = 4
        self.cfg = {k: getattr(a, k) for k in ("rise_m5", "rise_h1", "crowd_h1", "crowd_m5", "dead_h", "dead_vol_h",
                                                "revival_vol_h1", "young_h", "pump_mc", "jump_m5", "jump_vol_m5")}

    # --- kandydaci
    def add(self, mint, src, **extra):
        if not mint or (src == "pump.fun" and mint in self.dropped):  # martwy launch nie wraca z listy launchy
            return None
        t = self.st["tokens"].get(mint)
        if t is None:
            t = self.st["tokens"][mint] = {"mint": mint, "added": int(time.time()), "src": [], "hist": [], "promo": [],
                                           "max_mc": 0.0, "age_h": None, "age_checked": 0}
            self.due[mint] = 0
        if src not in t["src"]:
            t["src"].append(src)
        for k, v in extra.items():
            if k == "promo":
                if v not in t["promo"]:
                    t["promo"].append(v)
            else:
                t[k] = v
        return t

    def feed_forensics(self):
        p = self.dir / "forensics_summary.json"
        try:
            s = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.http.health.setdefault("forensics", {})["last_err"] = int(time.time())
            return
        self.http.health["forensics"] = {"ok": 1, "err": 0, "last_ok": int(s.get("updated_at_ms", 0) / 1000), "last_err": None,
                                         "last_err_msg": None}
        for L in s.get("launches") or []:
            if time.time() - (L.get("ts") or 0) > 30 * 60:
                continue
            self.add(L["mint"], "pump.fun", created=L.get("ts"), creator=L.get("creator"),
                     forensics={k: L.get(k) for k in ("score", "bundle_pct", "dispersal_recipients_n", "why")})

    def feed_gecko(self):
        for dur, pages in (("5m", (1, 2)), ("1h", (1,))):
            for pg in pages:
                j = self.http.get("geckoterminal", f"{GECKO}/networks/solana/trending_pools?duration={dur}&page={pg}", 2.3) or {}
                for p in j.get("data") or []:
                    mint, _, _ = subject_token(p)
                    self.add(mint, f"gecko trending {dur}")
        for pg in (1, 2):
            j = self.http.get("geckoterminal", f"{GECKO}/networks/solana/new_pools?page={pg}", 2.3) or {}
            for p in j.get("data") or []:
                dex = ((p.get("relationships") or {}).get("dex") or {}).get("data", {}).get("id")
                if dex == "pump-fun":  # nowe krzywe pump.fun przychodza z forensics
                    continue
                mint, _, _ = subject_token(p)
                self.add(mint, "gecko nowa pula" + ("" if dex in LAUNCH_DEXES else f" ({dex})"))

    def feed_dex_promo(self):
        for path, tag in (("/token-boosts/latest/v1", "boost"), ("/token-boosts/top/v1", "top boost"), ("/token-profiles/latest/v1", "profil")):
            j = self.http.get("dexscreener-promo", DS + path, 1.1) or []
            for x in j if isinstance(j, list) else []:
                if x.get("chainId") == "solana":
                    self.add(x.get("tokenAddress"), "dexscreener " + tag, promo=tag)

    # --- wiek tokena (najstarsza pula: DexScreener + GeckoTerminal)
    def token_age(self, t):
        """Wiek z najstarszej pary DexScreener; GeckoTerminal (zna tez pule launchpadow) tylko gdy DexScreener daje mlody wiek,
        a token nie jest znanym swiezym launchem pump.fun - i w ramach budzetu na cykl (limit GeckoTerminal)."""
        now = time.time()
        if t["age_checked"] and now - t["age_checked"] < 3600:
            return t["age_h"]
        oldest = t.get("created") or None
        j = self.http.get("dexscreener", f"{DS}/token-pairs/v1/solana/{t['mint']}", 0.25) or []
        for p in j if isinstance(j, list) else []:
            c = (p.get("pairCreatedAt") or 0) / 1000
            if c and (oldest is None or c < oldest):
                oldest = c
        need_gecko = not t.get("created") and (oldest is None or (now - oldest) / 3600 < self.a.dead_h)
        g = {}
        if need_gecko and self.gecko_budget > 0:
            self.gecko_budget -= 1
            g = self.http.get("geckoterminal", f"{GECKO}/networks/solana/tokens/{t['mint']}/pools?page=1", 2.3) or {}
        complete = not need_gecko or bool(g)
        for p in g.get("data") or []:
            try:
                c = parse_ts(p["attributes"]["pool_created_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if oldest is None or c < oldest:
                oldest = c
        all_vol24 = sum(f(((p.get("volume") or {}).get("h24"))) for p in (j if isinstance(j, list) else []))
        all_vol1 = sum(f(((p.get("volume") or {}).get("h1"))) for p in (j if isinstance(j, list) else []))
        gv24 = sum(f(((p.get("attributes") or {}).get("volume_usd") or {}).get("h24")) for p in g.get("data") or [])
        gv1 = sum(f(((p.get("attributes") or {}).get("volume_usd") or {}).get("h1")) for p in g.get("data") or [])
        v24, v1 = max(all_vol24, gv24), max(all_vol1, gv1)
        t["dead_vol_h"] = max(0.0, (v24 - v1) / 23) if v24 else None
        t["age_h"] = (now - oldest) / 3600 if oldest else None
        if complete:
            t["age_checked"] = int(now)  # bez GeckoTerminal sprawdzimy ponownie w kolejnym cyklu
        return t["age_h"]

    # --- ceny i zdarzenia
    def priority(self, t, now):
        """0 = gorace (zdarzenie < 2 h), 1 = swieze z ruchem (MC >= small_mc), 2 = swieze male, 3 = reszta."""
        if any(now - e["ts"] < 2 * 3600 for e in self.ev_by_mint.get(t["mint"], [])):
            return 0
        if now - t["added"] < 3600:
            return 1 if t["max_mc"] >= self.a.small_mc else 2
        return 3

    def interval(self, t, now):
        return (30, 60, 180, 300)[self.priority(t, now)]

    def poll(self, max_calls):
        now = time.time()
        self.ev_by_mint = {}
        for e in self.st["events"]:
            if now - e["ts"] < 24 * 3600:
                self.ev_by_mint.setdefault(e["mint"], []).append(e)
        due = sorted((m for m, ts in self.due.items() if ts <= now and m in self.st["tokens"]),
                     key=lambda m: (self.priority(self.st["tokens"][m], now), self.due[m]))
        for i in range(0, min(len(due), max_calls * 30), 30):
            batch = due[i:i + 30]
            j = self.http.get("dexscreener", f"{DS}/tokens/v1/solana/{','.join(batch)}", 0.25)
            if j is None:
                for m in batch:
                    self.due[m] = now + 30
                continue
            best = {}
            for p in j if isinstance(j, list) else []:
                m = (p.get("baseToken") or {}).get("address")
                if m not in batch:
                    m = (p.get("quoteToken") or {}).get("address")
                if m in batch and f((p.get("liquidity") or {}).get("usd")) >= f(((best.get(m) or {}).get("liquidity") or {}).get("usd")):
                    best[m] = p
            for m in batch:
                t = self.st["tokens"][m]
                self.due[m] = now + self.interval(t, now)
                if m in best:
                    self.update(t, snapshot(best[m], now), now)
        self.prune(now)

    def update(self, t, s, now):
        self.st["counts"]["polled"] += 1
        t["last"] = s
        t["symbol"] = s["symbol"] or t.get("symbol")
        t["hist"] = ([[int(now), s["mc"]]] + t["hist"])[:120]
        t["max_mc"] = max(t["max_mc"], s["mc"])
        # losy wczesniejszych zdarzen tego tokena
        for e in self.ev_by_mint.get(t["mint"], []):
            e["mc_now"], e["max_mc"] = s["mc"], max(e.get("max_mc") or 0, s["mc"])
            e["min_mc"] = min(e.get("min_mc") or s["mc"], s["mc"])
            for k, sec in (("mc_5", 300), ("mc_15", 900), ("mc_60", 3600)):
                if e.get(k) is None and now - e["ts"] >= sec:
                    e[k] = s["mc"]
            e["sig"], e["why"] = signal(t, s, e)
            e["last"] = {k: s[k] for k in ("pc_m5", "pc_h1", "vol_m5", "vol_h1", "buys_m5", "sells_m5", "liq")}
        # wstepny filtr przed kosztownym sprawdzeniem wieku
        c = self.cfg
        if not (s["pc_m5"] >= min(c["rise_m5"], c["jump_m5"]) or s["pc_h1"] >= c["rise_h1"]
                or (mc_ago(t["hist"], now, 300) or 1e18) * (1 + c["rise_m5"] / 100) <= s["mc"]):
            return
        age = self.token_age(t)
        for typ, why in classify(s, age, t.get("dead_vol_h"), t["hist"], now, c):
            if any(e["mint"] == t["mint"] and e["type"] == typ and now - e["ts"] < EVENT_COOLDOWN_S for e in self.st["events"]):
                continue
            e = {"ts": int(now), "type": typ, "mint": t["mint"], "symbol": t.get("symbol"), "dex": s["dex"], "pair": s["pair"],
                 "reason": why, "age_h": round(age, 2) if age is not None else None, "mc0": s["mc"], "max_mc": s["mc"],
                 "min_mc": s["mc"], "mc_now": s["mc"], "pc_h1_at": s["pc_h1"], "pc_m5_at": s["pc_m5"], "src": list(t["src"]),
                 "forensics": t.get("forensics"), "promo": list(t["promo"])}
            e["sig"], e["why"] = signal(t, s, e)
            e["last"] = {k: s[k] for k in ("pc_m5", "pc_h1", "vol_m5", "vol_h1", "buys_m5", "sells_m5", "liq")}
            self.st["events"] = ([e] + self.st["events"])[:2000]
            self.ev_by_mint.setdefault(t["mint"], []).append(e)
            self.st["counts"]["events"] += 1
            self.due[t["mint"]] = now + 30
            link = f"https://pump.fun/coin/{t['mint']}" if t["mint"].endswith("pump") else f"https://dexscreener.com/solana/{s['pair']}"
            self.alerts.send(typ, f"{t.get('symbol') or t['mint'][:8]}: {why}; MC ${s['mc'] / 1000:.0f}k  {link}",
                             mint=t["mint"], sig=e["sig"])

    def prune(self, now):
        """Zostawiamy: tokeny ze zdarzeniem z ostatnich 24 h (sledzenie wyniku), 'sprawdzone' (MC >= proven_mc) przez keep_days
        (kandydaci do wybudzenia), swieze przez 2 h; tokeny bez zadnego handlu po 30 min wypadaja."""
        keep_s = self.a.keep_days * 86400
        recent = {e["mint"] for e in self.st["events"] if now - e["ts"] < 24 * 3600}
        for m, t in list(self.st["tokens"].items()):
            age_in = now - t["added"]
            proven = t["max_mc"] >= self.a.proven_mc
            if m in recent:
                continue
            small = t["max_mc"] < self.a.small_mc and not t["promo"]
            drop = ((not t.get("last") and age_in > 1800) or (small and age_in > 1200) or (not proven and age_in > 2 * 3600)
                    or (proven and age_in > keep_s))
            if drop:
                self.st["tokens"].pop(m, None)
                self.due.pop(m, None)
                self.dropped[m] = now
        self.dropped = {m: ts for m, ts in self.dropped.items() if now - ts < 3600}
        for m in self.st["tokens"]:
            self.due.setdefault(m, now)
        for m, c in list(self.st["hold"].items()):  # kandydaci TRZYMA SIE: 7 dni, martwe szybciej
            last = c.get("last") or {}
            if now - c["added"] > keep_s or (now - c["added"] > 12 * 3600 and last.get("active2h", 1) == 0 and last.get("vol_h", 1) == 0):
                self.st["hold"].pop(m, None)

    # --- TRZYMA SIE: test wytrzymalosci po wybiciu (tools/holding.py), Solana + Elysium, swiece 15 min z pump.fun v3
    def feed_elysium(self):
        """Nowe tokeny z launchera Elysium (logi TokenCreated z Blockscout), stronicowanie po blokach."""
        start = self.st.get("ely_block")
        if start is None:  # pierwszy start: tylko ostatnie ~7 dni
            j = self.http.get("elysium", f"{ELY_API}?module=block&action=getblocknobytime&timestamp={int(time.time()) - 7 * 86400}&closest=after", 0.5)
            start = int(((j or {}).get("result") or {}).get("blockNumber") or 0) if isinstance((j or {}).get("result"), dict) else 0
        for _ in range(5):
            j = self.http.get("elysium", f"{ELY_API}?module=logs&action=getLogs&address={ELY_LAUNCHER}&topic0={ELY_TOKEN_CREATED}"
                                         f"&fromBlock={start}&toBlock=latest", 0.5)
            logs = (j or {}).get("result") if isinstance((j or {}).get("result"), list) else []
            for lg in logs:
                tok = "0x" + lg["topics"][2][-40:] if len(lg.get("topics") or []) > 2 else None
                ts = int(lg.get("timeStamp") or "0x0", 16)
                if tok and time.time() - ts < 7 * 86400 and tok not in self.st["hold"]:
                    self.st["hold"][tok] = {"chain": ELY_CHAIN, "supply": None, "next": 0, "added": int(time.time()), "created": ts}
                start = max(start, int(lg.get("blockNumber") or "0x0", 16) + 1)
            if len(logs) < 1000:
                break
        self.st["ely_block"] = start

    def hold_candidates(self):
        for m, t in self.st["tokens"].items():
            s = t.get("last")
            if t["max_mc"] >= TAKEOFF_MC and s and s["price"] and m not in self.st["hold"]:
                self.st["hold"][m] = {"chain": SOL_CHAIN, "supply": s["mc"] / s["price"], "next": 0, "added": int(time.time()),
                                      "symbol": t.get("symbol"), "pair": s.get("pair"), "dex": s.get("dex")}

    def check_holding(self, budget):
        now = time.time()
        # Solana najpierw (kandydaci po wybiciu), potem Elysium; w grupie - najdluzej czekajacy
        due = sorted((m for m, c in self.st["hold"].items() if c["next"] <= now),
                     key=lambda m: (self.st["hold"][m]["chain"] != SOL_CHAIN, self.st["hold"][m]["next"]))[:budget]
        for m in due:
            c = self.st["hold"][m]
            j = self.http.get("pump.fun", f"{PF}/candles/{c['chain']}/{m}?res=15m&to={int(now * 1000)}", 0.4)
            arr = (j or {}).get("candles") if isinstance(j, dict) else j
            c["next"] = now + 900
            if not arr:
                c["fails"] = c.get("fails", 0) + 1
                if c["fails"] >= 4:
                    self.st["hold"].pop(m, None)
                continue
            mc_known = bool(c.get("supply"))
            f = assess(slots_from_candles(arr, now, c.get("supply")), mc_known)
            if not f:
                continue
            c["last"] = {k: f[k] for k in ("since_takeoff_h", "retain", "floor", "active2h", "vol_h", "swings", "current", "low6h", "high6h", "holding")}
            c["last"]["why_not"] = f["why_not"]
            if f["active2h"] == 0 and f["vol_h"] == 0 and now - c["added"] > 6 * 3600:
                c["next"] = now + 3600  # martwy: rzadziej
            self.hold_event(m, c, f, now)

    def hold_event(self, m, c, f, now):
        evs = [e for e in self.st["events"] if e["mint"] == m and e["type"] == "TRZYMA SIĘ" and now - e["ts"] < 24 * 3600]
        for e in evs:  # losy wczesniejszego sygnalu
            e["mc_now"], e["max_mc"] = f["current"], max(e.get("max_mc") or 0, f["current"])
            e["min_mc"] = min(e.get("min_mc") or f["current"], f["current"])
            for k, sec in (("mc_15", 900), ("mc_60", 3600)):
                if e.get(k) is None and now - e["ts"] >= sec:
                    e[k] = f["current"]
            e["sig"], e["why"] = holding_signal(f, e["mc0"])
            e["range6h"] = [f["low6h"], f["high6h"]]
            e["last"] = {"pc_m5": None, "pc_h1": None, "vol_m5": None, "vol_h1": f["vol_h"], "buys_m5": "–", "sells_m5": "–", "liq": None}
        if not f["holding"] or any(now - e["ts"] < 12 * 3600 for e in evs):
            return
        unit = "MC" if c.get("supply") else "cena"
        val = (lambda v: f"${v / 1000:.0f}k") if c.get("supply") else (lambda v: f"{v:.4g} USD")
        why = (f"{f['since_takeoff_h']:.1f} h od wybicia, handel ciagly ({f['active2h']:.0%} slotow), obrot ${f['vol_h'] / 1000:.1f}k/h, "
               f"{f['retain']:.0%} szczytu, {f['swings']} odbic; zakres 6 h: {val(f['low6h'])} - {val(f['high6h'])}")
        sym = c.get("symbol") or (self.st["tokens"].get(m) or {}).get("symbol")
        if not sym and c["chain"] == ELY_CHAIN:  # nazwa tokena z Blockscout (tylko przy sygnale)
            j = self.http.get("elysium", f"{ELY_API}?module=proxy&action=eth_call&to={m}&data=0x95d89b41&tag=latest", 0.5) or {}
            sym = c["symbol"] = abi_string(j.get("result"))
        e = {"ts": int(now), "type": "TRZYMA SIĘ", "mint": m, "symbol": sym, "chain": c["chain"], "unit": unit,
             "dex": c.get("dex") or ("elysium" if c["chain"] == ELY_CHAIN else None), "pair": c.get("pair"), "reason": why,
             "age_h": round(f["since_takeoff_h"], 2), "mc0": f["current"], "max_mc": f["current"], "min_mc": f["current"],
             "mc_now": f["current"], "pc_h1_at": None, "pc_m5_at": None, "range6h": [f["low6h"], f["high6h"]],
             "swings": f["swings"], "src": ["test wytrzymalosci"], "forensics": (self.st["tokens"].get(m) or {}).get("forensics"), "promo": []}
        e["sig"], e["why"] = holding_signal(f, f["current"])
        e["last"] = {"pc_m5": None, "pc_h1": None, "vol_m5": None, "vol_h1": f["vol_h"], "buys_m5": "–", "sells_m5": "–", "liq": None}
        self.st["events"] = ([e] + self.st["events"])[:2000]
        self.st["counts"]["events"] += 1
        link = f"https://pump.fun/coin/{m}" + ("?chain=eip155:99901" if c["chain"] == ELY_CHAIN else "")
        self.alerts.send("TRZYMA SIĘ", f"{sym or m[:8]}: {why}  {link}", mint=m, sig=e["sig"])

    # --- zapis
    def save(self):
        now = time.time()
        tokens = self.st["tokens"]
        slim = {m: {**t, "hist": t["hist"][:60]} for m, t in tokens.items()}
        self.state_path.with_suffix(".tmp").write_text(json.dumps({**self.st, "tokens": slim}), encoding="utf-8")
        os.replace(self.state_path.with_suffix(".tmp"), self.state_path)
        ev = self.st["events"]
        summ = {"updated_at_ms": int(now * 1000), "rules": self.cfg,
                "counts": {**self.st["counts"], "tracked": len(tokens),
                           "proven": sum(t["max_mc"] >= self.a.proven_mc for t in tokens.values()),
                           "due_now": sum(1 for v in self.due.values() if v <= now)},
                "sources": self.http.health, "events": ev[:400],
                "holding_watch": sorted(({"mint": m, "chain": c["chain"], "symbol": c.get("symbol"), **c["last"]}
                                         for m, c in self.st["hold"].items() if c.get("last") and c["last"].get("active2h", 0) > 0),
                                        key=lambda x: -x.get("vol_h", 0))[:150],
                "effectiveness": outcome_stats([e for e in ev if now - e["ts"] >= 3600])}
        p = self.dir / "radar_summary.json"
        p.with_suffix(".tmp").write_text(json.dumps(summ), encoding="utf-8")
        os.replace(p.with_suffix(".tmp"), p)

    def run(self):
        last_feed = {"forensics": 0, "gecko": 0, "promo": 0, "elysium": 0}
        for m in self.st["tokens"]:
            self.due.setdefault(m, 0)
        while True:
            try:
                now = time.time()
                if now - last_feed["forensics"] >= 15:
                    last_feed["forensics"] = now
                    self.feed_forensics()
                if now - last_feed["gecko"] >= self.a.gecko_interval:
                    last_feed["gecko"] = now
                    self.feed_gecko()
                if now - last_feed["promo"] >= 60:
                    last_feed["promo"] = now
                    self.feed_dex_promo()
                if now - last_feed["elysium"] >= 120:
                    last_feed["elysium"] = now
                    self.feed_elysium()
                self.gecko_budget = 4
                self.poll(self.a.calls_per_cycle)
                self.hold_candidates()
                self.check_holding(self.a.hold_per_cycle)
                self.save()
            except Exception as e:  # noqa: BLE001
                log(f"blad cyklu radaru: {type(e).__name__}: {e}")
            time.sleep(self.a.interval)


def parser():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("V2_2_PAPER_DIR", str(ROOT / "paper_trading")))
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--calls-per-cycle", type=int, default=10, help="maks. zapytan /tokens/v1 na cykl (po 30 tokenow)")
    ap.add_argument("--gecko-interval", type=int, default=60)
    ap.add_argument("--rise-m5", type=float, default=40.0, help="wzrost %% w 5 min uznawany za ruch")
    ap.add_argument("--rise-h1", type=float, default=150.0, help="wzrost %% w 1 h uznawany za ruch")
    ap.add_argument("--crowd-h1", type=int, default=300, help="min. zakupow w 1 h (tlum) dla PUMP PO STARCIE")
    ap.add_argument("--crowd-m5", type=int, default=80)
    ap.add_argument("--young-h", type=float, default=3.0)
    ap.add_argument("--pump-mc", type=float, default=30000.0)
    ap.add_argument("--dead-h", type=float, default=12.0)
    ap.add_argument("--dead-vol-h", type=float, default=300.0, help="maks. obrot $/h przed wybiciem, by uznac token za martwy")
    ap.add_argument("--revival-vol-h1", type=float, default=10000.0)
    ap.add_argument("--jump-m5", type=float, default=60.0)
    ap.add_argument("--jump-vol-m5", type=float, default=20000.0)
    ap.add_argument("--proven-mc", type=float, default=25000.0, help="token, ktory mial taki MC, jest pamietany do wybudzenia")
    ap.add_argument("--keep-days", type=float, default=7.0)
    ap.add_argument("--small-mc", type=float, default=10000.0, help="swiezy token ponizej takiego MC po 20 min wypada z obserwacji")
    ap.add_argument("--hold-per-cycle", type=int, default=15, help="ile tokenow na cykl sprawdzac testem wytrzymalosci")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start radaru: katalog {d}, cykl {a.interval}s, do {a.calls_per_cycle * 30} tokenow na cykl")
    Radar(d, a).run()


if __name__ == "__main__":
    main()
