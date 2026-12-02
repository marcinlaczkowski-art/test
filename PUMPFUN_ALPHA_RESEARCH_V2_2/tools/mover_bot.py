"""
Bot NAJWIEKSI GRACZE (PAPIER - tylko symulacja, bez kluczy i bez prawdziwych transakcji).

Zrodlo: zakladka "Najwieksi gracze" w aplikacji pump.fun (frontend-api-v3 /coins/boards/movers - monety z najwiekszym
wzrostem ceny, wszystkie sieci i launchpady), czytana co --board-every s.
Zasady jak w bocie popularne ze strumieniem (popstream), tylko inna lista - wyniki mozna porownac:
  * moneta mlodsza niz 12 h, MC >= $30k, obrot 1 h >= $10k, plynnosc >= $10k, >= 100 posiadaczy, top 10 <= 50%,
    bezpieczenstwo pump.fun = allow (odsiewa monety sprzed kilku minut za $3-10k MC, ktorych na tej liscie jest duzo),
  * szybka: zakres ceny w ostatniej godzinie >= 25%, obrot w >= 3/4 swiec 1 min,
  * trend ROSNĄCY (swiece 1 min, okna 4 i 12 min) i nie przegrzany.
Wyjscie: v0 +10% po kosztach, v3 ruchomy cel (-10% od szczytu, nie nizej niz +10%), najpozniej po 2 h. Bez stop-lossa.
Ceny monet Solana ze strumienia (tools/price_stream.py) co ~1 s; inne sieci z API pump.fun co 5 s.

  python tools/mover_bot.py --dir paper_trading
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.hold_bot import PF, log  # noqa: E402
from tools.pop_bot import PopBot, parser as pop_parser  # noqa: E402

MOVERS = f"{PF}/coins/boards/movers"


class MoverBot(PopBot):
    NAME = "moverbot"
    BOARD_URL = MOVERS
    LIST_NAME = "Najwięksi gracze"

    def __init__(self, d, a, get=None, alerts=None):
        super().__init__(d, a, get, alerts)
        self.TITLE = "Bot NAJWIĘKSI GRACZE"


def parser():
    ap = pop_parser()
    ap.set_defaults(name="moverbot", res="1m", interval=1.0, api_price_every=5.0, use_stream=True)
    return ap


def main():
    a = parser().parse_args()
    d = Path(a.dir)
    d.mkdir(parents=True, exist_ok=True)
    log(f"start bota NAJWIEKSI GRACZE (PAPIER): monety < {a.max_age_h:g} h z listy movers, strategie {a.strategies}")
    MoverBot(d, a).run()


if __name__ == "__main__":
    main()
