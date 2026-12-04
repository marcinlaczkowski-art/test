"""
Mapa ruchu monety (czyste funkcje, bez sieci): szczyty i dolki wahniec ze swiec, typowa wielkosc wahniec, obecna faza.

Zygzak: szczyt jest potwierdzony, gdy cena spadnie od niego o >= th (np. 7%), dolek - gdy wzrosnie od niego o >= th.
Na tej podstawie:
  * typowy spadek / wzrost = mediana ostatnich 4 wahniec,
  * faza: WZROST (od ostatniego dolka), KOREKTA (spadek od szczytu mniejszy niz typowy), GŁĘBOKA KOREKTA (>= typowy spadek,
    ale powyzej poprzedniego dolka), SPADEK (ponizej poprzedniego dolka - nizszy dolek, trend sie lamie),
  * wyzsze dolki: ostatni potwierdzony dolek wyzej niz poprzedni.
Wejscie "dolek wahniecia" (bot DOJRZAŁE — dolki): cena zeszla od ostatniego szczytu o >= r x typowy spadek, dolek wyzej niz
poprzedni (wyzsze dolki), odbicie od dolka >= bounce i cena wciaz co najmniej 0,3 x typowy spadek pod szczytem (nie na szczycie fali).
"""
import statistics as S


def zigzag(bars, th):
    """Slupki (o, h, l, c, vol) -> (potwierdzone [(typ 'H'/'L', cena, indeks)], kierunek 1/-1/0, biezace ekstremum (cena, indeks))."""
    piv, d = [], 0
    if not bars:
        return piv, d, (None, None)
    hi, hi_i, lo, lo_i = bars[0][1], 0, bars[0][2], 0
    for k, b in enumerate(bars):
        h, low = b[1], b[2]
        if d == 0:
            if h >= hi:
                hi, hi_i = h, k
            if low <= lo:
                lo, lo_i = low, k
            if h >= lo * (1 + th) and lo_i <= hi_i:  # pierwszy ruch w gore o th - dolek potwierdzony
                piv.append(("L", lo, lo_i))
                d, hi, hi_i = 1, h, k
            elif low <= hi * (1 - th) and hi_i <= lo_i:  # pierwszy ruch w dol o th - szczyt potwierdzony
                piv.append(("H", hi, hi_i))
                d, lo, lo_i = -1, low, k
        elif d == 1:
            if h >= hi:
                hi, hi_i = h, k
            if low <= hi * (1 - th):
                piv.append(("H", hi, hi_i))
                d, lo, lo_i = -1, low, k
        else:
            if low <= lo:
                lo, lo_i = low, k
            if h >= lo * (1 + th):
                piv.append(("L", lo, lo_i))
                d, hi, hi_i = 1, h, k
    return piv, d, ((hi, hi_i) if d >= 0 else (lo, lo_i))


def swing_map(bars, th=0.07):
    """Mapa ruchu albo None (za malo wahniec)."""
    if not bars or len(bars) < 30:
        return None
    piv, d, ext = zigzag(bars, th)
    highs = [p for p in piv if p[0] == "H"]
    lows = [p for p in piv if p[0] == "L"]
    drops = [1 - c[1] / a[1] for a, c in zip(piv, piv[1:]) if a[0] == "H" and c[0] == "L"]
    rises = [c[1] / a[1] - 1 for a, c in zip(piv, piv[1:]) if a[0] == "L" and c[0] == "H"]
    if not highs or not lows or not drops:
        return None
    cur = bars[-1][3]
    last_h = highs[-1]
    low_since = min(b[2] for b in bars[last_h[2]:])
    md = S.median(drops[-4:])
    fell = 1 - low_since / last_h[1]
    higher_lows = len(lows) >= 2 and lows[-1][1] >= lows[-2][1]
    if d == 1 and piv[-1][0] == "L":
        phase = "WZROST"
    elif low_since <= lows[-1][1]:
        phase = "SPADEK"
    elif fell >= md:
        phase = "GŁĘBOKA KOREKTA"
    else:
        phase = "KOREKTA"
    return {"phase": phase, "price": cur, "last_high": last_h[1], "last_low": lows[-1][1], "prev_low": lows[-2][1] if len(lows) >= 2 else None,
            "low_since_high": low_since, "from_high": cur / last_h[1] - 1, "from_low": cur / low_since - 1,
            "fell": fell, "typ_drop": md, "typ_rise": S.median(rises[-4:]) if rises else None, "higher_lows": higher_lows,
            "swings": len(piv), "mins_since_high": len(bars) - 1 - last_h[2]}


def dip_entry(mp, r=0.5, bounce=0.01, min_swings=4):
    """Z mapy ruchu: (True, opis) gdy kupic na dolku wahniecia, inaczej (False, powod)."""
    if not mp or mp["swings"] < min_swings or mp["prev_low"] is None:
        return False, "za mało wahnięć do oceny"
    if mp["phase"] == "WZROST":
        return False, "trwa wzrost (szczyt fali) — wejście dopiero po korekcie"
    if not mp["higher_lows"]:
        return False, "brak wyższych dołków"
    if mp["low_since_high"] <= mp["last_low"]:
        return False, "niższy dołek — trend się łamie"
    if mp["fell"] < r * mp["typ_drop"]:
        return False, f"blisko szczytu fali (spadek {mp['fell']:.0%} < {r:.0%} typowego {mp['typ_drop']:.0%})"
    if mp["from_low"] < bounce:
        return False, "czekam na odbicie od dołka"
    if mp["price"] > mp["last_high"] * (1 - 0.3 * mp["typ_drop"]):
        return False, "odbicie za wysoko — znów przy szczycie"
    return True, f"dołek wahnięcia: −{mp['fell']:.0%} od szczytu (typowo −{mp['typ_drop']:.0%}), odbicie +{mp['from_low']:.0%}, wyższe dołki"


def osc_signal(bars, th=0.07, min_rise=0.12, min_swings=6, low_part=0.25, bounce=0.02, stop_below=0.07):
    """Falowanie (bot DOJRZAŁE — falowanie): ostatnie 3 h swiec 1 min. (sygnal albo None, powod).
    Moneta faluje: >= min_swings potwierdzonych wahniec >= th, typowy wzrost (mediana 4 ostatnich dolek->szczyt) >= min_rise.
    Kupno: cena w dolnej czesci zakresu 3 h (<= dolek + low_part x zakres) i odbicie >= bounce od dolka 5 min.
    Plan: cel o1 = cena x (1 + 0,6 x typowy wzrost), cel o2 = 75% zakresu, wyjscie dolem = dolek zakresu - stop_below."""
    if not bars or len(bars) < 60:
        return None, "za mało świec"
    win = bars[-180:]
    piv, _d, _e = zigzag(win, th)
    rises = [c[1] / a[1] - 1 for a, c in zip(piv, piv[1:]) if a[0] == "L" and c[0] == "H"]
    if len(piv) < min_swings or not rises:
        return None, f"za mało wahnięć ({len(piv)} < {min_swings})"
    typ = S.median(rises[-4:])
    if typ < min_rise:
        return None, f"wahnięcia za małe (typowo +{typ:.0%} < +{min_rise:.0%})"
    hi, lo = max(b[1] for b in win), min(b[2] for b in win)
    c, rng = win[-1][3], hi - lo
    pos = (c - lo) / rng if rng > 0 else 1.0
    if pos > low_part:
        return None, f"cena w {pos:.0%} zakresu — czekam na dolną część (≤ {low_part:.0%})"
    low5 = min(b[2] for b in win[-5:])
    if c < low5 * (1 + bounce):
        return None, "dolna część zakresu — czekam na odbicie"
    return {"price": c, "lo": lo, "hi": hi, "typ_rise": typ, "swings": len(piv), "pos": pos,
            "tp1": c * (1 + 0.6 * typ), "tp2": lo + 0.75 * rng, "stop": lo * (1 - stop_below)}, \
        f"falowanie: {len(piv)} wahnięć, typowo +{typ:.0%}, cena w {pos:.0%} zakresu 3 h, odbicie od dołka"
