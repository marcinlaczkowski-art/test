"""Zbior treningowy z danych kolektorow: sekwencje pierwszych sekund zycia monety + etykiety wybicia.

Cel modelu (zgodnie z przykladami z listy Popularne: 22x, 110x, 198x): ocenic po --window-s sekundach od startu, czy moneta wybije.
Etykiety (progi w configs/default.yaml):
  y_2m      kapitalizacja w ciagu kolejnych horizon_s (2 min) >= MC(t0) * (1 + growth_threshold)   [cel z zadania]
  peak_xN   najwyzsza kapitalizacja do 1 h / 6 h / 24 h jako wielokrotnosc MC(t0) (krzywa + swiece po migracji)
  popular   moneta trafila na liste Popularne (zdarzenie z market_collector) w ciagu 24 h
Brak zagladania w przyszlosc: cechy tylko z transakcji <= t0; podzial chronologiczny po czasie startu; skaler liczony tylko na train.

Funkcje rdzenia dzialaja na listach (testowane bez polars/torch); load_* i TokenDataset uzywaja polars / torch (komputer z GPU).
"""
import math
from bisect import bisect_right

from src.data.events import TOKEN_SUPPLY_RAW, curve_progress

SLOT_S = 0.4
SEQ_FEATURES = ("side", "log_sol", "log_tok", "log_px_rel", "progress", "is_creator", "is_new_wallet", "cum_net_sol",
                "log_buyers", "top_wallet_share", "dt")


def mc_sol(t):
    vtr = t["vtr"]
    return (t["vsr"] / 1e9) / (vtr / 1e6) * TOKEN_SUPPLY_RAW / 1e6 if vtr else 0.0


def trade_time_s(t, slot0=None, mode="slot"):
    """Czas transakcji w s: 'slot' (dokladny porzadek w lancuchu, 0,4 s na slot), 'recv' (czas odbioru), 'chain' (czas bloku, 1 s)."""
    if mode == "slot" and t.get("slot") is not None and slot0 is not None:
        return (t["slot"] - slot0) * SLOT_S
    if mode == "recv" and t.get("recv_ms"):
        return t["recv_ms"] / 1000.0
    return float(t["ts"])


def sort_trades(trades):
    return sorted(trades, key=lambda t: (t.get("slot") or 0, t.get("ev") or 0, t.get("recv_ms") or 0))


def sequence(trades, window_s, max_len=256, creator=None, time_mode="slot"):
    """Transakcje jednej monety (posortowane) -> (cechy [n][len(SEQ_FEATURES)], timespans [n], n) dla okna [start, start+window_s].
    Czas liczony od pierwszej transakcji monety."""
    if not trades:
        return [], [], 0
    slot0 = trades[0].get("slot")
    t_start = trade_time_s(trades[0], slot0, time_mode)
    px0 = None
    seen, buyers, net_tok, cum_net = set(), set(), {}, 0.0
    feats, spans, prev = [], [], t_start
    for t in trades:
        ts = trade_time_s(t, slot0, time_mode)
        if ts - t_start > window_s:
            break
        sol, tok = t["sol"] / 1e9, t["tok"] / 1e6
        px = (t["vsr"] / 1e9) / (t["vtr"] / 1e6) if t["vtr"] else 0.0
        px0 = px0 or px or None
        u = t["user"]
        new = u not in seen
        seen.add(u)
        sign = 1.0 if t["is_buy"] else -1.0
        if t["is_buy"]:
            buyers.add(u)
        net_tok[u] = net_tok.get(u, 0.0) + sign * tok
        cum_net += sign * sol
        top = max(net_tok.values()) / 1e9 if net_tok else 0.0
        feats.append([sign, math.log1p(sol), math.log1p(tok / 1e3), math.log(px / px0) if px and px0 else 0.0,
                      curve_progress(t["rtr"]), 1.0 if creator and u == creator else 0.0, 1.0 if new else 0.0, cum_net,
                      math.log1p(len(buyers)), max(0.0, top), ts - prev])
        spans.append(max(ts - prev, 1e-3))
        prev = ts
        if len(feats) >= max_len:
            break
    return feats, spans, len(feats)


def mc_at(trades, t_s, slot0=None, time_mode="slot"):
    """Kapitalizacja (SOL) po ostatniej transakcji <= t_s (czas wzgledny od startu)."""
    t0 = trade_time_s(trades[0], slot0, time_mode)
    times = [trade_time_s(t, slot0, time_mode) - t0 for t in trades]
    i = bisect_right(times, t_s) - 1
    return mc_sol(trades[i]) if i >= 0 else None


def labels(trades, window_s, horizon_s=120.0, growth=0.20, max_drawdown=None, peaks_h=(1, 6, 24), candles=None, sol_usd=None,
           popular_ts=None, time_mode="slot"):
    """Etykiety dla jednej monety. candles: [(t_unix, high_usd)] po migracji (cena w USD) - do szczytow po krzywej; wymaga sol_usd
    (kurs SOL w chwili startu), by porownac z MC krzywej w SOL. popular_ts: czas wejscia na liste Popularne (unix) albo None."""
    if not trades:
        return None
    slot0 = trades[0].get("slot")
    t0_abs = float(trades[0]["ts"])
    rel = [trade_time_s(t, slot0, time_mode) - trade_time_s(trades[0], slot0, time_mode) for t in trades]
    i0 = bisect_right(rel, window_s) - 1
    mc0 = mc_sol(trades[i0])
    if mc0 <= 0:
        return None
    fut = [mc_sol(trades[i]) for i in range(i0 + 1, len(trades)) if rel[i] <= window_s + horizon_s]
    mx = max(fut, default=mc0)
    mn = min(fut, default=mc0)
    y = mx >= mc0 * (1 + growth)
    if max_drawdown is not None and mn < mc0 * (1 - max_drawdown):
        y = False
    out = {"mc0_sol": mc0, "y_2m": bool(y), "max_2m": mx / mc0, "min_2m": mn / mc0, "n_trades_window": i0 + 1}
    for h in peaks_h:
        lim = window_s + h * 3600
        pk = max((mc_sol(trades[i]) for i in range(i0 + 1, len(trades)) if rel[i] <= lim), default=mc0)
        if candles and sol_usd:
            pk_usd = max((hi for ts, hi in candles if ts - t0_abs <= lim and ts - t0_abs > window_s), default=0.0)
            pk = max(pk, pk_usd * TOKEN_SUPPLY_RAW / 1e6 / sol_usd)
        out[f"peak_x{h}h"] = pk / mc0
    out["popular_24h"] = bool(popular_ts and 0 <= popular_ts - t0_abs <= 86400)
    return out


def chrono_split(items, key, fracs=(0.7, 0.15, 0.15)):
    """Podzial chronologiczny (bez mieszania): najstarsze -> train, potem val, najnowsze -> test."""
    s = sorted(items, key=key)
    n = len(s)
    a = int(n * fracs[0])
    b = int(n * (fracs[0] + fracs[1]))
    return s[:a], s[a:b], s[b:]


def fit_scaler(seqs):
    """Srednia i odchylenie kazdej cechy - TYLKO z sekwencji treningowych."""
    k = len(SEQ_FEATURES)
    n, s1, s2 = 0, [0.0] * k, [0.0] * k
    for seq in seqs:
        for row in seq:
            n += 1
            for j, v in enumerate(row):
                s1[j] += v
                s2[j] += v * v
    mean = [x / n if n else 0.0 for x in s1]
    std = [math.sqrt(max(s2[j] / n - mean[j] ** 2, 1e-12)) if n else 1.0 for j in range(k)]
    return {"mean": mean, "std": [x if x > 1e-6 else 1.0 for x in std]}


def apply_scaler(seq, sc):
    return [[(v - sc["mean"][j]) / sc["std"][j] for j, v in enumerate(row)] for row in seq]


def pad(seq, spans, max_len):
    """-> (x [max_len][k], spans [max_len], mask [max_len]) - dopelnienie zerami, maska 1 dla prawdziwych krokow."""
    k = len(SEQ_FEATURES)
    n = min(len(seq), max_len)
    x = [list(r) for r in seq[:n]] + [[0.0] * k for _ in range(max_len - n)]
    sp = list(spans[:n]) + [1e-3] * (max_len - n)
    return x, sp, [1.0] * n + [0.0] * (max_len - n)


# ---------------------------------------------------------------- wczytywanie (polars) i Dataset (torch) - komputer z GPU
def load_trades(root, days=None):
    """Wszystkie transakcje z {root}/trades/<dni>/*.parquet -> polars DataFrame posortowany po (mint, slot, ev)."""
    import polars as pl
    from pathlib import Path
    pats = [str(p / "*.parquet") for p in sorted((Path(root) / "trades").iterdir()) if p.is_dir() and (not days or p.name in days)]
    return pl.concat([pl.scan_parquet(p) for p in pats]).sort(["mint", "slot", "ev"]).collect()


def build_examples(df_trades, tokens=None, popular=None, cfg=None):
    """polars DataFrame transakcji -> lista przykladow {mint, t0, seq, spans, n, labels}. Tylko monety, ktorych start widzielismy
    (pierwsza transakcja w ciagu 5 s od CreateEvent, gdy podano tokens) - inaczej sekwencja nie zaczyna sie od narodzin."""
    cfg = cfg or {}
    w, mx = cfg.get("window_s", 60), cfg.get("max_len", 256)
    created = {r["mint"]: r for r in tokens.to_dicts()} if tokens is not None else None
    pop = {r["mint"]: r["ts"] for r in popular.to_dicts()} if popular is not None else {}
    out = []
    for (mint,), g in df_trades.group_by(["mint"], maintain_order=True):
        tr = g.to_dicts()
        if created is not None:
            c = created.get(mint)
            if not c or abs((tr[0]["recv_ms"] or 0) - (c["recv_ms"] or 0)) > 5000:
                continue
        creator = (created or {}).get(mint, {}).get("creator") if created else tr[0].get("creator")
        seq, sp, n = sequence(tr, w, mx, creator, cfg.get("time_mode", "slot"))
        lab = labels(tr, w, cfg.get("horizon_s", 120), cfg.get("growth_threshold", 0.2), cfg.get("max_drawdown"),
                     popular_ts=pop.get(mint), time_mode=cfg.get("time_mode", "slot"))
        if n and lab:
            out.append({"mint": mint, "t0": tr[0]["ts"], "seq": seq, "spans": sp, "n": n, "labels": lab})
    return out


def torch_dataset(examples, scaler, max_len=256, target="y_2m"):
    """Przyklady -> torch Dataset (x, timespans, mask, y)."""
    import torch
    from torch.utils.data import Dataset

    class TokenDataset(Dataset):
        def __len__(self):
            return len(examples)

        def __getitem__(self, i):
            e = examples[i]
            x, sp, m = pad(apply_scaler(e["seq"], scaler), e["spans"], max_len)
            y = e["labels"][target]
            return (torch.tensor(x, dtype=torch.float32), torch.tensor(sp, dtype=torch.float32), torch.tensor(m, dtype=torch.float32),
                    torch.tensor(float(y), dtype=torch.float32))
    return TokenDataset()
