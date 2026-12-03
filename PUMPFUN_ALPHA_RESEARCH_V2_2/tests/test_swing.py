"""Mapa ruchu (tools/swing.py): szczyty i dolki z wahniec, faza, wejscie na dolku wahniecia."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.swing import dip_entry, swing_map, zigzag  # noqa: E402


def path(points, steps=6):
    """Odcinki liniowe miedzy punktami -> slupki 1 min (o, h, l, c, vol)."""
    xs = []
    for a, b in zip(points, points[1:]):
        xs += [a + (b - a) * k / steps for k in range(steps)]
    xs.append(points[-1])
    return [(x, x, x, x, 10) for x in xs]


# rosnace fale: dolki 1.0 -> 1.1 -> 1.2, szczyty 1.3 -> 1.45; typowy spadek ok. 20%
UP_WAVES = [1.0, 1.3, 1.1, 1.45, 1.2, 1.6]


def test_zigzag_pivots():
    piv, d, ext = zigzag(path(UP_WAVES), 0.07)
    assert [p[0] for p in piv] == ["L", "H", "L", "H", "L"] and d == 1 and abs(ext[0] - 1.6) < 1e-9


def test_phases_and_dip_entry():
    up = swing_map(path(UP_WAVES))
    assert up["phase"] == "WZROST" and up["higher_lows"]
    ok, why = dip_entry(up)
    assert not ok and "szczyt fali" in why  # na szczycie fali - nie kupuje
    shallow = swing_map(path(UP_WAVES + [1.55]))  # tylko -3% od szczytu
    assert not dip_entry(shallow)[0]
    dip = swing_map(path(UP_WAVES + [1.36, 1.39]))  # -15% od szczytu (typowo ok. -17%), wyzszy dolek, odbicie +2%
    assert dip["phase"] in ("KOREKTA", "GŁĘBOKA KOREKTA")
    ok, why = dip_entry(dip)
    assert ok and "dołek wahnięcia" in why
    broken = swing_map(path(UP_WAVES + [1.15, 1.17]))  # ponizej poprzedniego dolka 1.2
    assert broken["phase"] == "SPADEK" and not dip_entry(broken)[0]


def test_too_few_swings():
    assert swing_map(path([1.0, 1.02, 1.01], 20)) is None
    ok, why = dip_entry(None)
    assert not ok and "za mało" in why
