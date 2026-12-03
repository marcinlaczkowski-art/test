"""
Ksztalty przebiegu ceny po migracji z tasm transakcji (paczka dzienna export/DAY.tar.gz) - test pre-rejestrowanej hipotezy
"wolnej migracji" (reports/MIGRATION_SHAPES_PREREGISTRATION.md). Progi i definicje sa stale - nie zmieniac po obejrzeniu danych.

  python tools/migration_shapes.py --day 2026-12-03            # pobiera paczke z serwera
  python tools/migration_shapes.py --dir rozpakowana_paczka    # paczka juz rozpakowana (katalogi migrations/, migrations_late/)
"""
import argparse
import glob
import gzip
import json
import math
import os
import statistics as S
import tarfile
import tempfile
import urllib.request
from collections import Counter

EXPORT = "https://pumpfun.agentlead.cloud/live/export"
REF_WIN = (30, 90)            # cena odniesienia: mediana transakcji 30-90 s po migracji
MIN_TAPE_S = 3600             # populacja: >= 60 min tasmy po migracji
SURVIVE_S = 3600              # przetrwala: cena do 60 min >= p0
A_WIN_S, A_MULT, A_DD, A_END = 7200, 2.0, -0.35, 1.5
SLOW_MIN, FAST_MIN = 30.0, 10.0
BUYERS_N, EARLY_S = 100, 120


def load(root):
    """{mint: (meta, [transakcje], czas zapisu tasmy s)} z migrations/ i migrations_late/ (polaczone, bez duplikatow)."""
    out = {}
    for sub in ("migrations", "migrations_late"):
        for f in glob.glob(os.path.join(root, sub, "*", "*.json.gz")):
            try:
                j = json.load(gzip.open(f, "rt", encoding="utf-8"))
            except (OSError, ValueError):
                continue
            meta = j.get("meta") or {}
            m = meta.get("mint") or os.path.basename(f).split(".")[0]
            old = out.get(m)
            rec = j.get("recorded_at") or 0
            rec = rec / 1000 if rec > 1e11 else rec
            out[m] = ((old[0] if old and old[0] else meta), (old[1] if old else []) + (j.get("trades") or []), max(rec, old[2] if old else 0))
    for m, (meta, tr, rec) in out.items():
        seen, uniq = set(), []
        for t in tr:
            k = (t.get("tx"), t.get("ts"), t.get("side"), t.get("base"), t.get("trader"))
            if k not in seen:
                seen.add(k)
                uniq.append(t)
        out[m] = (meta, uniq, rec)
    return out


def price(t):
    try:
        if t.get("px"):
            return float(t["px"])
        tok = int(t["base"]) / 10 ** int(t["base_dec"])
        usd = float(t.get("usd") or 0)
        return usd / tok if tok > 0 and usd > 0 else None
    except (KeyError, TypeError, ValueError):
        return None


def analyze(meta, trades, recorded_at=None):
    """Wynik jednej migracji albo None (poza populacja). Pokrycie = czas zapisu tasmy - migracja (nie ostatnia transakcja:
    martwa moneta bez transakcji tez jest w populacji, inaczej wynik bylby zawyzony)."""
    t0 = (meta.get("graduated_timestamp") or 0) / 1000
    if not t0:
        return None
    pts = sorted((t["ts"] / 1000, p, t.get("side"), float(t.get("usd") or 0), t.get("trader")) for t in trades
                 if t.get("ts") and (p := price(t)))
    post = [x for x in pts if x[0] >= t0]
    cover = (recorded_at or (post[-1][0] if post else 0)) - t0
    if not post or cover < MIN_TAPE_S:
        return None
    ref = [x[1] for x in post if REF_WIN[0] <= x[0] - t0 <= REF_WIN[1]]
    if not ref:
        return None
    p0 = S.median(ref)

    def last_before(s):
        x = [y[1] for y in post if y[0] <= t0 + s]
        return x[-1] if x else p0
    survived = last_before(SURVIVE_S) >= p0
    win = [x for x in post if REF_WIN[1] <= x[0] - t0 <= A_WIN_S]
    end = win[-1][1] if win else p0
    t2x = next((x[0] for x in win if x[1] >= A_MULT * p0), None)
    A = bool(t2x and min(x[1] for x in win if x[0] <= t2x) / p0 - 1 >= A_DD and end >= A_END * p0)
    peak = max((x[1] for x in win), default=p0)
    dump = peak >= 2 * p0 and end <= 0.2 * p0
    created = (meta.get("created_timestamp") or 0) / 1000
    lg = (t0 - created) / 60 if created else None
    buyers = len({x[4] for x in post if x[0] - t0 <= EARLY_S and x[2] == "buy" and x[4]})
    grp = None if lg is None else ("wolna (>= 30 min)" if lg >= SLOW_MIN else "szybka (< 10 min)" if lg < FAST_MIN else "srednia (10-30 min)")
    return {"mint": meta.get("mint"), "symbol": meta.get("symbol"), "program": meta.get("program"), "t0": t0, "launch_grad_min": lg,
            "group": grp, "buyers2": buyers, "survived": survived, "A": A, "dump": dump, "peak": peak / p0 - 1, "end": end / p0 - 1,
            "tape_min": cover / 60}


def fisher_greater(a, b, c, d):
    """Jednostronny dokladny test Fishera: P(X >= a) dla tabeli [[a, b], [c, d]] (wiersz 1 = grupa testowana, kolumna 1 = sukces)."""
    n1, n2, k, n = a + b, c + d, a + c, a + b + c + d

    def lc(x, y):
        return math.lgamma(x + 1) - math.lgamma(y + 1) - math.lgamma(x - y + 1)
    tot = lc(n, k)
    return sum(math.exp(lc(n1, x) + lc(n2, k - x) - tot) for x in range(a, min(n1, k) + 1))


def report(rows):
    lines = [f"migracje w populacji (tasma zapisana >= {MIN_TAPE_S // 60} min po migracji): {len(rows)}; programy: {Counter(r['program'] for r in rows).most_common(5)}",
             f"przetrwalo 60 min: {sum(r['survived'] for r in rows)}, trwaly wzrost (A): {sum(r['A'] for r in rows)}, pompa i zrzut: {sum(r['dump'] for r in rows)}"]
    by = {}
    for r in rows:
        if r["group"]:
            by.setdefault(r["group"], []).append(r)
    for g, rs in sorted(by.items()):
        lines.append(f"  {g:<22} n={len(rs):>3}  przetrwalo {sum(r['survived'] for r in rs):>3} ({sum(r['survived'] for r in rs) / len(rs):.0%})"
                     f"  A {sum(r['A'] for r in rs)}  pompa i zrzut {sum(r['dump'] for r in rs)}")
    slow, fast = by.get("wolna (>= 30 min)", []), by.get("szybka (< 10 min)", [])
    if slow and fast:
        a, c = sum(r["survived"] for r in slow), sum(r["survived"] for r in fast)
        p = fisher_greater(a, len(slow) - a, c, len(fast) - c)
        lines.append(f"H1 (pierwotna): wolna {a}/{len(slow)} vs szybka {c}/{len(fast)} przetrwalo; Fisher jednostronny p = {p:.4f} -> "
                     + ("POTWIERDZONA (p < 0,05)" if p < 0.05 else "NIEPOTWIERDZONA"))
    hi = [r for r in rows if r["buyers2"] >= BUYERS_N]
    lo = [r for r in rows if r["buyers2"] < BUYERS_N]
    if hi and lo:
        a, c = sum(r["survived"] for r in hi), sum(r["survived"] for r in lo)
        lines.append(f"pomocnicza (opisowo): >= {BUYERS_N} kupujacych w {EARLY_S} s: {a}/{len(hi)} vs {c}/{len(lo)} przetrwalo; "
                     f"p = {fisher_greater(a, len(hi) - a, c, len(lo) - c):.4f}")
    lines.append("trwaly wzrost (A): " + ", ".join(f"{r['symbol']} ({r['program']}, migracja {r['launch_grad_min'] or 0:.0f} min po starcie, szczyt {r['peak']:+.0%})"
                                                 for r in sorted(rows, key=lambda r: -r["peak"]) if r["A"]))
    return "\n".join(lines)


def fetch(day, dest):
    p = os.path.join(dest, f"{day}.tar.gz")
    req = urllib.request.Request(f"{EXPORT}/{day}.tar.gz", headers={"User-Agent": "research-client"})
    with urllib.request.urlopen(req, timeout=120) as r, open(p, "wb") as f:
        f.write(r.read())
    with tarfile.open(p) as t:
        t.extractall(os.path.join(dest, "x"), filter="data")
    return os.path.join(dest, "x")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day")
    ap.add_argument("--dir")
    ap.add_argument("--json", help="zapisz wiersze do pliku")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = a.dir or fetch(a.day, tmp)
        rows = [r for meta, tr, rec in load(root).values() if (r := analyze(meta, tr, rec))]
        print(report(rows))
        if a.json:
            json.dump(rows, open(a.json, "w", encoding="utf-8"))


if __name__ == "__main__":
    main()
