"""
Ocena trendu tokena ze swiec (czyste funkcje, bez sieci). Okna liczone w swiecach, wiec dzialaja dla 5 i 15 min
(bot POPULARNE uzywa swiec 5 min: krotkie okno = 4 swiece = 20 min, dlugie = 12 swiec = 1 h).

Szesc testow, kazdy daje 1 punkt (0-6):
  1. krotka srednia (EMA 4 swiec) powyzej dlugiej (EMA 12 swiec),
  2. cena powyzej dlugiej sredniej,
  3. wzrost w krotkim oknie (4 swiece),
  4. wzrost w dlugim oknie (12 swiec),
  5. wyzsze dolki: dolek ostatnich 4 swiec wyzej niz 4 swiec wczesniej,
  6. linia trendu (regresja log ceny z 8 swiec) w gore.
Etykieta: ROSNĄCY (>= RISING_MIN pkt), SPADKOWY (<= FALLING_MAX pkt), inaczej BOCZNY.
PRZEGRZANY: wzrost w krotkim oknie > OVERHEAT (pionowa swieca - czesto szczyt pompy) - wtedy nie kupujemy.

Uwaga z badania (dataset 29.11-1.12, swiece 15 min, ~16,5 tys. probek; mlode aktywne tokeny ~1,6 tys.):
sama etykieta trendu NIE przewidywala wyniku w kolejnych 2 h (szansa na +10% po kosztach: rosnacy 23%, boczny 26%,
spadkowy 22%). Filtr jest wymaganiem uzytkownika - jego skutecznosc sprawdza papier na zywo.
"""
import math

RISING_MIN = 5
FALLING_MAX = 2
OVERHEAT = 1.0  # +100% w krotkim oknie
MIN_BARS = 13


def ema(xs, n):
    a, e = 2 / (n + 1), xs[0]
    for x in xs[1:]:
        e = a * x + (1 - a) * e
    return e


def slope(xs):
    """Nachylenie regresji liniowej log(ceny) na swiece."""
    ys = [math.log(x) for x in xs]
    n = len(ys)
    mx, my = (n - 1) / 2, sum(ys) / n
    den = sum((i - mx) ** 2 for i in range(n))
    return sum((i - mx) * (y - my) for i, y in enumerate(ys)) / den if den else 0.0


def candles_to_bars(candles, slot=300):
    """Swiece pump.fun v3 -> [(o, h, l, c, vol)] w slotach `slot` s, puste sloty uzupelnione ostatnim zamknieciem."""
    rows = sorted(((int(c["openTimeMs"]) // 1000, float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]),
                    float(c.get("volumeUsd") or 0)) for c in candles), key=lambda r: r[0])
    out, prev = [], None
    for ts, o, h, lo, c, v in rows:
        s = ts - ts % slot
        if prev is not None:
            if s == prev:  # ta sama swieca - laczymy
                po, ph, pl, _, pv = out[-1]
                out[-1] = (po, max(ph, h), min(pl, lo), c, pv + v)
                continue
            while prev + slot < s:
                p = out[-1][3]
                out.append((p, p, p, p, 0.0))
                prev += slot
        out.append((o, h, lo, c, v))
        prev = s
    return out


def trend_features(bars):
    """bars: [(o, h, l, c, vol)], najnowsza na koncu. Potrzeba >= MIN_BARS swiec."""
    if len(bars) < MIN_BARS:
        return None
    closes = [b[3] for b in bars]
    if min(closes[-MIN_BARS:]) <= 0:
        return None
    c = closes[-1]
    e4, e12 = ema(closes[-24:], 4), ema(closes[-36:], 12)
    ch_s, ch_l = c / closes[-5] - 1, c / closes[-13] - 1
    low_now, low_prev = min(b[2] for b in bars[-4:]), min(b[2] for b in bars[-8:-4])
    sl = slope(closes[-8:])
    checks = {"krótka średnia nad długą": e4 > e12, "cena nad długą średnią": c > e12, "wzrost w krótkim oknie": ch_s > 0,
              "wzrost w długim oknie": ch_l > 0, "wyższe dołki": low_now > low_prev, "linia trendu w górę": sl > 0}
    score = sum(checks.values())
    label = "ROSNĄCY" if score >= RISING_MIN else "SPADKOWY" if score <= FALLING_MAX else "BOCZNY"
    return {"score": score, "label": label, "overheated": ch_s > OVERHEAT, "change_short": round(ch_s, 4),
            "change_long": round(ch_l, 4), "slope": round(sl, 5), "checks": checks}


def activity(bars, n=12):
    """Jak szybko i jak czesto zmienia sie cena w ostatnich n swiecach (12 x 5 min = 1 h):
    range = najwyzsza / najnizsza cena - 1, active = ile swiec mialo obrot, move = srednia zmiana na swiece."""
    if not bars or len(bars) < n:
        return None
    last = bars[-n:]
    lo = min(b[2] for b in last)
    if lo <= 0:
        return None
    moves = [abs(b[3] / b[0] - 1) for b in last if b[0] > 0]
    return {"range": round(max(b[1] for b in last) / lo - 1, 4), "active": sum(1 for b in last if b[4] > 0), "n": n,
            "move": round(sum(moves) / len(moves), 4) if moves else 0.0}


def dip_rebound(bars, dip=0.05, rebound=0.02, look=40, low_n=8, max_up=0.30):
    """Wejscie na dolku: w ostatnich `look` swiecach byl szczyt, po nim spadek >= dip do dolka (w ostatnich low_n swiecach),
    a teraz cena odbila od dolka o >= rebound (ale nie wiecej niz max_up - nie gonimy pionowej swiecy) i ostatnia swieca rosnie.
    bars: [(o, h, l, c, vol)], najnowsza na koncu. Zwraca {"drop", "up", "ok"} albo None (za malo swiec)."""
    if len(bars) < low_n + 4:
        return None
    w = bars[-look:]
    n = len(w)
    lo_i = min(range(n - low_n, n), key=lambda i: w[i][2])
    low = w[lo_i][2]
    before = w[:lo_i]
    if not before or low <= 0:
        return None
    peak = max(b[1] for b in before)
    c = w[-1][3]
    drop, up = low / peak - 1, c / low - 1
    ok = drop <= -dip and rebound <= up <= max_up and lo_i < n - 1 and c > w[-2][3]
    return {"drop": round(drop, 4), "up": round(up, 4), "ok": bool(ok)}


def is_rising(f):
    """Warunek kupna: trend rosnacy i nie przegrzany."""
    return bool(f) and f["label"] == "ROSNĄCY" and not f["overheated"]
