"""
Bot POPULARNE (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji).

Wejscie: moneta, ktora NOWO pojawila sie w pierwszej --top (domyslnie 30) listy "Popularne" na pump.fun
(ta sama lista co zakladka na stronie glownej: frontend-api-v3 /coins/boards/trending; Solana, Elysium, BSC i inne sieci pump.fun).
Pierwszy odczyt listy jest tylko punktem odniesienia (nie kupujemy wszystkiego naraz), ta sama moneta najwyzej raz na --cooldown-h.
Wyjscie: te same 3 strategie co bot TRZYMA SIE (tools/hold_bot.py): v0 +10% i koniec, v1 +10% i ponowne wejscia,
v3 ruchomy cel i ponowne wejscia; bez stop-lossa. Ceny: ostatnia transakcja pump.fun v3 (dziala dla wszystkich sieci z listy).
Lista zmienia sie powoli (ok. 2 z 30 monet w 5 min), wiec sprawdzamy ja co --board-every s.
Brak historii listy = brak backtestu: wynik pokaze dopiero papier na zywo.

  python tools/pop_bot.py --dir paper_trading
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, HoldBot, log, parser as hold_parser  # noqa: E402

BOARD = f"{PF}/coins/boards/trending"


def board_coins(j, top):
    """Odpowiedz listy -> [(pozycja, moneta)] dla pierwszych `top`."""
    coins = (j or {}).get("coins") if isinstance(j, dict) else None
    return [(i + 1, c) for i, c in enumerate((coins or [])[:top]) if c.get("mint") and c.get("chain_id")]


class PopBot(HoldBot):
    NAME = "popbot"
    TITLE = "Bot POPULARNE"
    ENTRY_RULE = "moneta, która nowo weszła na listę Popularne na pump.fun"

    def __init__(self, d, a, get=None, alerts=None):
        super().__init__(d, a, get, alerts)
        self.ENTRY_RULE = f"moneta, która nowo weszła do pierwszych {a.top} listy Popularne na pump.fun (ta sama moneta najwyżej raz na {a.cooldown_h:g} h)"
        self.st.setdefault("board", {"mints": None, "ts": 0, "last_signal": {}})
        self.next_board = 0.0
        self.last_board = []

    def new_signals(self):
        now = time.time()
        if now < self.next_board:
            return []
        self.next_board = now + self.a.board_every
        rows = board_coins(self.get(f"{BOARD}?limit={max(self.a.top, 30)}"), self.a.top)
        if not rows:
            log("lista Popularne niedostepna - pomijam cykl")
            return []
        b = self.st["board"]
        cur = [c["mint"] for _, c in rows]
        # pierwszy odczyt albo dluga przerwa (np. restart po godzinie) - tylko nowy punkt odniesienia
        baseline = b["mints"] is None or now - b["ts"] > self.a.max_board_gap_s
        prev = set(b["mints"] or [])
        out = []
        if not baseline:
            for rank, c in rows:
                m = c["mint"]
                if m in prev or now - b["last_signal"].get(m, 0) < self.a.cooldown_h * 3600:
                    continue
                b["last_signal"][m] = int(now)
                out.append({"mint": m, "chain": c["chain_id"], "symbol": (c.get("symbol") or "").strip() or None,
                            "reason": f"nowa na liście Popularne (#{rank}), MC ${(c.get('usd_market_cap') or 0) / 1000:.0f}k, "
                                      f"obrót 1 h ${(c.get('volume_1h_usd') or 0) / 1000:.0f}k"})
        b["mints"], b["ts"] = cur, int(now)
        b["last_signal"] = {m: t for m, t in b["last_signal"].items() if now - t < self.a.cooldown_h * 3600}
        self.last_board = [{"rank": r, "mint": c["mint"], "chain": c["chain_id"], "symbol": (c.get("symbol") or "").strip(),
                            "mc": c.get("usd_market_cap"), "vol_1h": c.get("volume_1h_usd")} for r, c in rows]
        if out:
            log(f"nowe na liscie Popularne: {', '.join(e['symbol'] or e['mint'][:8] for e in out)}")
        return out

    def extra_summary(self):
        return {"board": self.last_board, "board_ts": self.st["board"]["ts"]}


def parser():
    ap = hold_parser()
    ap.add_argument("--top", type=int, default=30, help="ile pierwszych monet z listy Popularne obserwujemy")
    ap.add_argument("--cooldown-h", type=float, default=12.0, help="ta sama moneta najwyzej raz na tyle godzin")
    ap.add_argument("--board-every", type=float, default=60.0, help="co ile sekund czytamy liste")
    ap.add_argument("--max-board-gap-s", type=int, default=900, help="dluzsza przerwa = nowy punkt odniesienia, bez kupowania")
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota POPULARNE (PAPIER): top {a.top}, strategie {a.strategies}, cel +{a.take_profit:.0%} po kosztach, bez stop-lossa")
    PopBot(d, a).run()


if __name__ == "__main__":
    main()
