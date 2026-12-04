"""
Wspolna lista sygnalow dla botow swieze PumpSwap (tylko odczyt danych, bez transakcji).

Jeden proces co --every s czyta liste monet po migracji (pump.fun /coins/boards/graduated), dla swiezych monet Solany
(< --max-grad-min min po migracji) szuka puli i pobiera swiece 1 min, i zapisuje to jako jeden odczyt do {dir}/hub_graduated.json
(seq, ts, rows: rank, coin, pool, venue, bars). Boty z --hub-file (np. symulacja realna "wspolna lista") nie czytaja listy same:
kazda strategia stosuje swoje filtry do TEGO SAMEGO odczytu, w tej samej chwili - roznice w wynikach wynikaja wtedy tylko
z zasad strategii, a nie z tego, kiedy ktory bot akurat odczytal liste. Przy okazji mniej zapytan do API pump.fun.

  python tools/signal_hub.py --dir paper_trading
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.grad_bot import GRADUATED, SOL_PREFIX, GradBot, PoolCache, parser as grad_parser  # noqa: E402
from tools.hold_bot import log  # noqa: E402
from tools.pop_bot import board_coins  # noqa: E402

HUB_FILE = "hub_graduated.json"


class SignalHub(GradBot):
    NAME = "signalhub"

    def __init__(self, d, a, get=None, alerts=None):
        super().__init__(d, a, get, alerts)
        self.seq = 0

    def snapshot(self, now=None):
        """Jeden odczyt listy -> dict zapisany do pliku (atomowo) albo None, gdy lista niedostepna."""
        now = now or time.time()
        rows = board_coins(self.get(f"{GRADUATED}?limit={self.a.top}"), self.a.top)
        if not rows:
            log("lista monet po migracji niedostepna - pomijam odczyt")
            return None
        out = []
        for rank, c in rows:
            grad_ts = (c.get("graduated_timestamp") or 0) / 1000
            if not str(c.get("chain_id", "")).startswith(SOL_PREFIX) or not grad_ts or (now - grad_ts) / 60 >= self.a.max_grad_min:
                continue
            pool, venue = PoolCache.shared(self.get)(c, grad_ts, now)
            if not pool:
                continue
            bars = self.bars(c["chain_id"], c["mint"])
            out.append({"rank": rank, "coin": c, "pool": pool, "venue": venue, "bars": (bars or [])[-12:]})
        self.seq += 1
        snap = {"seq": f"{int(now)}-{self.seq}", "ts": now, "rows": out}
        p = self.dir / HUB_FILE
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap), encoding="utf-8")
        os.replace(tmp, p)
        return snap

    def run(self):
        while True:
            t = time.time()
            try:
                self.snapshot(t)
            except Exception as e:  # noqa: BLE001
                log(f"blad wspolnej listy: {type(e).__name__}: {e}")
            time.sleep(max(0.5, self.a.every - (time.time() - t)))


def parser():
    ap = grad_parser()
    ap.set_defaults(name="signalhub", strategies="v0")
    ap.add_argument("--every", type=float, default=3.0, help="co ile s nowy odczyt listy")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"wspolna lista sygnalow: odczyt co {a.every:g} s, monety do {a.max_grad_min:g} min po migracji -> {d / HUB_FILE}")
    SignalHub(d, a).run()


if __name__ == "__main__":
    main()
