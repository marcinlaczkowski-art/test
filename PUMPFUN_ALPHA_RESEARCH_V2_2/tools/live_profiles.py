"""
Strategie do wyboru w bocie livepart: kazda = zasady wejscia jednego z botow swieze PumpSwap (te same argumenty co w
docker-compose.yml) + jedna strategia wyjscia tego bota. Identyfikator: "bot:strategia", np. "gradpart2:p1".
Wybor zapisywany w {dir}/livepart_config.json (strona bota, usluga tools/live_config_server.py).
"""
import json
import os
import time

FILTERS = {"min_launch_grad_min": 5.0, "min_mc": 30000.0}
BOTS = {
    "gradbot": ("Świeże PumpSwap", {"max_hold_h": 0.25}, ("v0", "v3")),
    "gradsafe": ("Świeże PumpSwap — bez przegrzanych", {"max_hold_h": 0.25, "max_momentum": 0.30}, ("v0", "v3")),
    "gradpart": ("Świeże PumpSwap — zysk częściami", {"max_hold_h": 1.0}, ("p0", "p1")),
    "gradfilt": ("Świeże PumpSwap — z filtrami", {"max_hold_h": 0.25, **FILTERS}, ("v0", "v3")),
    "gradpartf": ("Świeże PumpSwap — częściami z filtrami", {"max_hold_h": 1.0, **FILTERS}, ("p0", "p1")),
    "gradpart2": ("Świeże PumpSwap — częściami, ostry filtr", {"max_hold_h": 1.0, **FILTERS, "max_grad_min": 2.0, "max_momentum": 0.30}, ("p0", "p1")),
    # bez limitu wieku monety: takze stare monety, ktore po dniach nagle migruja (np. MoonMan 3.12 - 66 h od startu)
    "gradold": ("Świeże PumpSwap — także stare monety (bez limitu wieku)", {"max_hold_h": 0.25, "max_age_h": 1e6}, ("v0", "v3")),
    "gradpartold": ("Świeże PumpSwap — zysk częściami, także stare monety", {"max_hold_h": 1.0, "max_age_h": 1e6}, ("p0", "p1")),
    # kopia gradpartf p1 z limitem 20 min zamiast 60: w symulacji realnej 2 (2-3.12) pozycje zamykane po limicie 60 min daly -$231
    # na 49 wejsciach (zysk 6%), a trzymane > 30 min prawie zawsze tracily
    "gradpartf20": ("Świeże PumpSwap — częściami z filtrami, limit 20 min", {"max_hold_h": 20 / 60, **FILTERS}, ("p1",)),
}
STRAT_NAMES = {"v0": "sprzedaż przy +10%", "v3": "ruchomy cel", "p0": "częściowo +50/+100/+150%",
               "p1": "częściowo +50/+100/+150%, reszta chroniona na +10%"}
PROFILES = {f"{b}:{k}": {"bot": b, "strategy": k, "label": f"{label} — {STRAT_NAMES[k]}", "args": args}
            for b, (label, args, keys) in BOTS.items() for k in keys}
# strategie Bota V3 (tools/live_v3.py) - osobny silnik; nie wchodza do "all" w symulacjach realnych (maja wlasne symulacje: Bot V3)
V3_PROFILES = {"v3:BM30": ("BM30", "Bot V3 — potwierdzenie (+30 s), mikrostruktura (napływ kupujących), limit 30 min")}
PROFILES = {**{pid: {"bot": "v3", "strategy": k, "label": label, "args": {}, "engine": "v3"} for pid, (k, label) in V3_PROFILES.items()},
            **PROFILES}  # domyslna strategia na poczatku listy na stronie
# ustawiane na stronie: (domyslnie, min, maks)
LIMITS = {"max_entry_gap": (0.10, 0.0, 1.0), "max_impact": (0.10, 0.0, 1.0), "daily_loss_usd": (15.0, 1.0, 1000.0),
          "max_buys_day": (30, 1, 500), "max_open": (3, 1, 50)}
DEFAULT = {"profiles": ["v3:BM30"], "stake": 5.0, "running": True, "pump_only": False, **{k: v[0] for k, v in LIMITS.items()}}
ALL = "all"
AUTO = "auto"  # meta-strategia: strategia z najlepszym, istotnie dodatnim wynikiem symulacji realnej z ostatnich godzin
MIN_STAKE = 1.0


def config_path(d, name="livepart"):
    return d / f"{name}_config.json"


def normalize(cfg, max_stake):
    """Poprawna konfiguracja albo ValueError. profiles: lista identyfikatorow albo ["all"]."""
    if not isinstance(cfg, dict):
        raise ValueError("zła konfiguracja")
    prof = cfg.get("profiles")
    if isinstance(prof, str):
        prof = [prof]
    if not isinstance(prof, list) or not prof or not all(isinstance(p, str) for p in prof):
        raise ValueError("brak strategii")
    if AUTO in prof:
        prof = [AUTO]
    elif ALL in prof:
        prof = [ALL]
    elif any(p not in PROFILES for p in prof):
        raise ValueError("nieznana strategia")
    try:
        stake = float(cfg.get("stake"))
    except (TypeError, ValueError):
        raise ValueError("zła stawka") from None
    if not (MIN_STAKE <= stake <= max_stake):
        raise ValueError(f"stawka musi być od ${MIN_STAKE:g} do ${max_stake:g}")
    running = cfg.get("running", True)
    if not isinstance(running, bool):
        raise ValueError("zła wartość running")
    pump_only = cfg.get("pump_only", DEFAULT["pump_only"])
    if not isinstance(pump_only, bool):
        raise ValueError("zła wartość pump_only")
    out = {"profiles": prof, "stake": round(stake, 2), "running": running, "pump_only": pump_only}
    for k, (dflt, lo, hi) in LIMITS.items():
        v = cfg.get(k, dflt)
        try:
            v = int(v) if isinstance(dflt, int) else float(v)
        except (TypeError, ValueError):
            raise ValueError(f"zła wartość {k}") from None
        if not (lo <= v <= hi):
            raise ValueError(f"{k} musi być od {lo:g} do {hi:g}")
        out[k] = v
    return out


def active_ids(cfg):
    if AUTO in cfg["profiles"]:
        return []  # wybiera LiveRunner.auto_pick
    return [p for p in PROFILES if p not in V3_PROFILES] if ALL in cfg["profiles"] else list(cfg["profiles"])


def bootstrap_low(xs, n=1000, q=0.10, seed=7):
    """Dolna granica sredniej z bootstrapu (domyslnie 10. percentyl - jednostronnie 90%)."""
    import random
    rnd = random.Random(seed)
    means = sorted(sum(rnd.choice(xs) for _ in xs) / len(xs) for _ in range(n))
    return means[int(q * n)]


def auto_rank(closed_by_key, now, window_h=6.0, min_n=30, group=None):
    """Strategie z przewaga, od najlepszej: {klucz: [(exit_ts, pnl_usd, grupa)]} -> ([klucze], opis).
    Warunki: >= min_n zamknietych w oknie i dolna granica bootstrapu sredniej (90%) > 0; kolejnosc - wynik laczny."""
    ok, info = [], []
    for k, rows in closed_by_key.items():
        xs = [p for t, p, g in rows if now - t <= window_h * 3600 and (group is None or g == group)]
        if len(xs) < min_n:
            info.append(f"{k}: {len(xs)} transakcji (za mało)")
            continue
        lo = bootstrap_low(xs)
        info.append(f"{k}: {len(xs)} transakcji, wynik ${sum(xs):+.2f}, dolna granica {lo:+.3f}")
        if lo > 0:
            ok.append((sum(xs), k))
    return [k for _, k in sorted(ok, reverse=True)], info


def auto_pick(closed_by_key, now, window_h=6.0, min_n=30, group=None):
    r, info = auto_rank(closed_by_key, now, window_h, min_n, group)
    return (r[0] if r else None), info


def auto_choose(ranked, prev_top2, prev_pick):
    """Histereza: nowa strategia tylko, gdy jest w top-2 teraz i w poprzedniej ocenie; inaczej poprzednia (jesli nadal ma przewage);
    gdy zadna - brak (bot nie kupuje)."""
    top2 = ranked[:2]
    stable = [k for k in top2 if k in (prev_top2 or [])]
    if prev_pick in top2:  # obecna nadal w czolowce - bez zmiany (mniej przeskakiwania)
        return prev_pick
    if stable:
        return stable[0]
    return prev_pick if prev_pick in ranked else None


def load(d, max_stake, name="livepart"):
    try:
        raw = json.loads(config_path(d, name).read_text(encoding="utf-8"))
        return {**normalize(raw, max_stake), "updated_at": raw.get("updated_at")}
    except (OSError, ValueError, json.JSONDecodeError):
        return {**DEFAULT, "updated_at": None}


def save(d, cfg, max_stake):
    c = {**normalize(cfg, max_stake), "updated_at": int(time.time())}
    p = config_path(d)
    p.with_suffix(".tmp").write_text(json.dumps(c), encoding="utf-8")
    os.replace(p.with_suffix(".tmp"), p)
    return c
