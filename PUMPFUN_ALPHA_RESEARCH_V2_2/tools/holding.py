"""
'TRZYMA SIE' - test wytrzymalosci tokena po wybiciu (czyste funkcje, bez sieci).

Badanie (29.11-1.12.2026, ~2000 tokenow: graduacje pump.fun + aktywne pule z GeckoTerminal, swiece 15 min z pump.fun v3):
w pierwszej godzinie po wybiciu nic nie odroznia 'runnera' od pump&dumpa (ok. 46% tokenow zalamuje sie w ciagu 12 h).
Odroznia go dopiero wytrzymalosc: gdy >= 6 h po wybiciu token nadal ma nieprzerwany handel (transakcje w >= 90% slotow
15-min z ostatnich 2 h), obrot >= $3k/h, cene >= 15% szczytu, MC >= $25k i za soba >= 1 odbicie (>= +25% po spadku >= 15%),
to w kolejnych 12 h: 50% dalej faluje i rosnie (bazowo ~17%), 25% sie zalamuje, mediana maksimum x1,6, 56% dochodzi do x1,5.
Proba jest mala (16 sygnalow) - wynik do potwierdzenia na zywo (statystyki skutecznosci radaru).
"""
SLOT = 900
TAKEOFF_MC = 30000.0
RULE = {"min_hours": 6.0, "active2h": 0.9, "vol_h": 3000.0, "retain": 0.15, "mc_min": 25000.0, "swings": 1}


def slots_from_candles(candles, now, supply=None):
    """Swiece pump.fun v3 ({openTimeMs, open, high, low, close, volumeUsd}) -> sloty 15 min [ts, o, h, l, c, vol, aktywny],
    puste sloty wypelnione ostatnim zamknieciem az do 'now'. Wartosci = MC (gdy znana podaz) albo cena."""
    k = supply or 1.0
    rows = sorted(((int(c["openTimeMs"]) // 1000, float(c["open"]) * k, float(c["high"]) * k, float(c["low"]) * k,
                    float(c["close"]) * k, float(c.get("volumeUsd") or 0)) for c in candles), key=lambda r: r[0])
    if not rows:
        return []
    out, i, ts = [], 0, rows[0][0] - rows[0][0] % SLOT
    end = max(rows[-1][0], int(now) - SLOT)
    while ts <= end:
        if i < len(rows) and rows[i][0] - rows[i][0] % SLOT == ts:
            agg = [r for r in rows[i:] if r[0] - r[0] % SLOT == ts]
            i += len(agg)
            out.append([ts, agg[0][1], max(r[2] for r in agg), min(r[3] for r in agg), agg[-1][4], sum(r[5] for r in agg), 1])
        else:
            p = out[-1][4]
            out.append([ts, p, p, p, p, 0.0, 0])
        ts += SLOT
    return out


def swings(closes, down=0.15, up=0.25):
    """Ile razy po spadku >= down cena odbila >= up od dolka."""
    if not closes:
        return 0
    n, peak, trough, state = 0, closes[0], closes[0], "up"
    for x in closes[1:]:
        if state == "up":
            peak = max(peak, x)
            if x <= peak * (1 - down):
                state, trough = "down", x
        else:
            trough = min(trough, x)
            if x >= trough * (1 + up):
                n, state, peak = n + 1, "up", x
    return n


def assess(slots, mc_known=True, rule=RULE):
    """Ocena w ostatnim slocie. mc_known=False (np. Elysium bez podazy): progi MC pomijane, start = pierwszy slot."""
    if len(slots) < 9:
        return None
    if mc_known:
        k0 = next((k for k, r in enumerate(slots) if r[4] >= TAKEOFF_MC), None)
        # wybicie musi byc widoczne w danych (start ponizej polowy progu) - stare, duze tokeny to nie ten wzorzec
        if k0 is None or k0 == 0 or slots[0][4] > 0.5 * TAKEOFF_MC:
            return None
    else:
        k0 = 0
    w = slots[k0:]
    kp = max(range(len(w)), key=lambda i: w[i][2])
    peak, cur = w[kp][2], w[-1][4]
    last2h, last1h, last6h = slots[-8:], slots[-4:], slots[-24:]
    f = {"since_takeoff_h": (len(w) - 1) * SLOT / 3600, "peak": peak, "current": cur, "retain": cur / peak if peak else 0,
         "floor": min(r[4] for r in w[kp:]) / peak if peak else 0, "active2h": sum(r[6] for r in last2h) / len(last2h),
         "vol_h": sum(r[5] for r in last1h), "swings": swings([r[4] for r in w]),
         "low6h": min(r[3] for r in last6h), "high6h": max(r[2] for r in last6h), "takeoff_ts": w[0][0]}
    why_not = []
    if f["since_takeoff_h"] < rule["min_hours"]:
        why_not.append(f"dopiero {f['since_takeoff_h']:.1f} h od wybicia")
    if f["active2h"] < rule["active2h"]:
        why_not.append(f"przerwy w handlu (aktywne {f['active2h']:.0%} slotow)")
    if f["vol_h"] < rule["vol_h"]:
        why_not.append(f"obrot ${f['vol_h']:.0f}/h")
    if f["retain"] < rule["retain"]:
        why_not.append(f"cena {f['retain']:.0%} szczytu")
    if mc_known and cur < rule["mc_min"]:
        why_not.append(f"MC ${cur / 1000:.0f}k")
    if f["swings"] < rule["swings"]:
        why_not.append("brak odbicia po spadku")
    f["holding"] = not why_not
    f["why_not"] = why_not
    return f


def holding_signal(f, entry_value):
    """Swiatlo dla zdarzenia TRZYMA SIE w danej chwili."""
    red, yel = [], []
    if entry_value and f["current"] <= 0.6 * entry_value:
        red.append(f"{(1 - f['current'] / entry_value) * 100:.0f}% ponizej poziomu z chwili sygnalu")
    if f["active2h"] < 0.6:
        red.append("handel zamiera")
    if f["current"] < f["low6h"] * 1.02 and f["retain"] < 0.2:
        yel.append("przy dolku z ostatnich 6 h")
    if f["vol_h"] < 3000:
        yel.append(f"maly obrot ${f['vol_h']:.0f}/h")
    if f["retain"] < 0.25:
        yel.append(f"cena tylko {f['retain']:.0%} szczytu")
    lvl = "red" if red else "yel" if yel else "grn"
    return lvl, (red or yel or ["trzyma poziom, handel ciagly (to nie znaczy, ze bedzie zysk)"])
