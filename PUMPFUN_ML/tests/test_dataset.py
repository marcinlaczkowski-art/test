from helpers import curve_after
from src.data.dataset import SEQ_FEATURES, apply_scaler, chrono_split, fit_scaler, labels, pad, sequence


def mk(slot, buy, sol_total, user="u", sol=10 ** 9, ts=1000):
    vs, vt, rt = curve_after(sol_total)
    return {"slot": slot, "ev": 0, "recv_ms": slot * 400, "ts": ts + int(slot * 0.4), "is_buy": buy, "sol": sol, "tok": 10 ** 12,
            "user": user, "vsr": vs, "vtr": vt, "rsr": 0, "rtr": rt}


def pump_coin():
    """Start, kilka kupna w 60 s, potem silny wzrost w kolejnych 2 min."""
    tr, tot = [], 0
    for i in range(10):
        tot += 10 ** 9
        tr.append(mk(i * 10, True, tot, user=f"w{i % 4}"))  # sloty 0..90 = 0..36 s
    for i in range(20):
        tot += 2 * 10 ** 9
        tr.append(mk(200 + i * 10, True, tot, user=f"b{i}"))  # 80..156 s
    return tr


def test_sequence_window_and_features():
    tr = pump_coin()
    seq, sp, n = sequence(tr, 60, creator="w0")
    assert n == 10 and len(seq[0]) == len(SEQ_FEATURES)
    assert seq[0][5] == 1.0 and seq[1][5] == 0.0  # tworca
    assert seq[4][6] == 0.0 and seq[1][6] == 1.0  # w0 drugi raz - nie nowy
    assert abs(sp[1] - 4.0) < 1e-9 and seq[-1][3] > 0  # Δt 10 slotow = 4 s; cena rosnie


def test_labels_growth_and_peaks():
    lab = labels(pump_coin(), 60, 120, 0.2)
    assert lab["y_2m"] and lab["max_2m"] > 1.2 and lab["peak_x1h"] >= lab["max_2m"]
    flat = [mk(i * 10, i % 2 == 0, 10 ** 9 if i % 2 == 0 else 0, user="x") for i in range(30)]
    assert not labels(flat, 60, 120, 0.2)["y_2m"]
    assert labels(pump_coin(), 60, popular_ts=1100)["popular_24h"]


def test_split_scaler_pad():
    items = [{"t0": t} for t in (5, 1, 3, 2, 4, 6, 7, 8, 9, 10)]
    tr, va, te = chrono_split(items, key=lambda x: x["t0"])
    assert [x["t0"] for x in tr] == list(range(1, 8)) and te[-1]["t0"] == 10
    seq, sp, n = sequence(pump_coin(), 60)
    sc = fit_scaler([seq])
    z = apply_scaler(seq, sc)
    assert abs(sum(r[1] for r in z) / n) < 1e-9
    x, s2, m = pad(z, sp, 16)
    assert len(x) == 16 and m[:n] == [1.0] * n and m[n:] == [0.0] * (16 - n)
