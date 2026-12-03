"""Ksztalty po migracji: cena odniesienia, przetrwanie, trwaly wzrost, martwa moneta w populacji, test Fishera, polaczenie tasm."""
import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.migration_shapes import analyze, fisher_greater, load, report  # noqa: E402

T0 = 1_796_256_000


def tr(s, px, side="buy", who="W"):
    return {"ts": (T0 + s) * 1000, "px": str(px), "side": side, "usd": "10", "trader": who, "tx": f"t{s}{side}{who}"}


def meta(created_min):
    return {"mint": "Mpump", "symbol": "M", "program": "pump", "graduated_timestamp": T0 * 1000, "created_timestamp": (T0 - created_min * 60) * 1000}


def test_outcomes_and_dead_coin_counted():
    up = [tr(60, 1.0)] + [tr(60 + i * 60, 1.0 + i * 0.05) for i in range(1, 110)]
    r = analyze(meta(45), up, T0 + 9000)
    assert r["survived"] and r["A"] and not r["dump"] and r["group"] == "wolna (>= 30 min)"
    dead = [tr(45, 1.0), tr(60, 1.0), tr(300, 3.0), tr(600, 0.01, "sell")]  # pompa, zrzut, potem brak transakcji
    r = analyze(meta(3), dead, T0 + 3700)
    assert r is not None and not r["survived"] and r["dump"] and r["group"] == "szybka (< 10 min)"
    assert analyze(meta(3), dead, T0 + 1800) is None  # tasma zapisana za wczesnie - poza populacja


def test_fisher_and_report(tmp_path):
    assert abs(fisher_greater(3, 13, 2, 65) - 0.047) < 0.002
    for sub, trades, rec in (("migrations", [tr(60, 1.0), tr(1000, 1.2)], T0 + 3620), ("migrations_late", [tr(1000, 1.2), tr(5000, 1.5)], T0 + 9000)):
        d = tmp_path / sub / "2026-12-03"
        d.mkdir(parents=True)
        with gzip.open(d / "Mpump.json.gz", "wt", encoding="utf-8") as f:
            json.dump({"meta": meta(40), "recorded_at": rec, "trades": trades}, f)
    (m, (mt, t, rec)), = load(str(tmp_path)).items()
    assert len(t) == 3 and rec == T0 + 9000  # duplikat usuniety, pokrycie z pozniejszej tasmy
    assert "przetrwalo 60 min: 1" in report([analyze(mt, t, rec)])
