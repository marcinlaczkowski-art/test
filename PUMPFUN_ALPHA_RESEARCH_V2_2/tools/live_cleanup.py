"""
Zwrot kaucji z kont bezwartosciowych tokenow w portfelu bota livepart.

Kazde konto tokena trzyma kaucje (~0.0015-0.002 SOL). Konto da sie zamknac dopiero, gdy jest puste, wiec dla tokenow, ktorych
sprzedaz dalaby mniej niz --max-value-sol (domyslnie 0.0005 SOL, albo nie ma zadnej trasy), narzedzie w jednej transakcji:
spala tokeny (Burn) i zamyka konto (CloseAccount) - kaucja wraca do portfela.
Pomija tokeny, ktore bot ma jeszcze w otwartych pozycjach (pliki livepart-*_state.json w --dir).

Domyslnie tylko pokazuje plan. Wykonanie: --execute.
  docker compose run --rm --no-deps -e LIVE_TRADING=YES livepart python PUMPFUN_ALPHA_RESEARCH_V2_2/tools/live_cleanup.py \
      --dir /data/paper --keypair /keys/livepart.json            # plan
  ... --execute                                                  # spalenie i zamkniecie
"""
import argparse
import glob
import json
import os
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.live_exec import TOKEN_PROGRAMS, WSOL, Executor, compact_u16, sign_tx  # noqa: E402
from tools.price_stream import b58decode  # noqa: E402


def burn_close_tx(owner, account, mint, token_program, amount, blockhash):
    """Transakcja legacy (bez podpisu): Burn(amount) + CloseAccount - konto puste, kaucja do wlasciciela."""
    keys = [b58decode(owner), b58decode(account), b58decode(mint), b58decode(token_program)]
    header = bytes([1, 0, 1])  # wlasciciel podpisuje (zapis); konto i mint - zapis; program - tylko odczyt
    burn = bytes([3]) + compact_u16(3) + bytes([1, 2, 0]) + compact_u16(9) + bytes([8]) + struct.pack("<Q", amount)
    close = bytes([3]) + compact_u16(3) + bytes([1, 0, 0]) + compact_u16(1) + bytes([9])
    msg = header + compact_u16(len(keys)) + b"".join(keys) + b58decode(blockhash) + compact_u16(2) + burn + close
    return compact_u16(1) + bytes(64) + msg


def held_by_bot(d):
    out = set()
    for f in glob.glob(str(d / "livepart-*_state.json")):
        try:
            st = json.load(open(f, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for s in (st.get("strategies") or {}).values():
            for p in s.get("open") or []:
                if (p.get("live") or {}).get("mode") == "NA ŻYWO" and (p["live"].get("tokens_left") or 0) > 0:
                    out.add(p["mint"])
    return out


def all_token_accounts(ex):
    out = []
    for prog in TOKEN_PROGRAMS:
        r, _ = ex.rpc("getTokenAccountsByOwner", [ex.pubkey, {"programId": prog}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        for acc in (r or {}).get("value") or [] if isinstance(r, dict) else []:
            i = acc["account"]["data"]["parsed"]["info"]
            out.append({"account": acc["pubkey"], "mint": i["mint"], "amount": int(i["tokenAmount"]["amount"]),
                        "program": prog, "lamports": int(acc["account"].get("lamports") or 0), "state": i.get("state")})
    return out


def plan(ex, d, max_value_lamports):
    skip = held_by_bot(d)
    rows = []
    for a in all_token_accounts(ex):
        if a["mint"] == WSOL:
            continue
        if a["mint"] in skip:
            rows.append({**a, "action": "pomijam - otwarta pozycja bota"})
            continue
        if a["state"] == "frozen":
            rows.append({**a, "action": "pomijam - konto zamrozone przez emitenta"})
            continue
        value = 0
        if a["amount"]:
            q = ex.quote(a["mint"], WSOL, a["amount"])
            value = int(q["outAmount"]) if q else 0
        if value > max_value_lamports:
            rows.append({**a, "value": value, "action": "pomijam - tokeny maja jeszcze wartosc (sprzedaj je)"})
            continue
        rows.append({**a, "value": value, "action": "spalam i zamykam" if a["amount"] else "zamykam (puste)"})
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="/data/paper")
    ap.add_argument("--keypair", default="/keys/livepart.json")
    ap.add_argument("--rpc-url", default=os.environ.get("SOLANA_RPC") or "https://api.mainnet-beta.solana.com")
    ap.add_argument("--jup-url", default="https://lite-api.jup.ag/swap/v1")
    ap.add_argument("--jup-price-url", default="https://lite-api.jup.ag/price/v3")
    ap.add_argument("--slippage-bps", type=int, default=1000)
    ap.add_argument("--confirm-timeout-s", type=float, default=30.0)
    ap.add_argument("--rpc-timeout-s", type=float, default=10.0)
    ap.add_argument("--max-value-sol", type=float, default=0.0005, help="tokeny warte mniej (sprzedaz) uznajemy za bezwartosciowe")
    ap.add_argument("--execute", action="store_true", help="naprawde spal tokeny i zamknij konta (bez tego - tylko plan)")
    a = ap.parse_args()
    a.live = True
    ex = Executor.from_args(a, {**os.environ, "LIVE_TRADING": "YES"})  # klucz potrzebny tez do planu (adres portfela)
    if not ex.live:
        raise SystemExit(f"nie wczytano klucza: {ex.why_dry}")
    rows = plan(ex, Path(a.dir), int(a.max_value_sol * 1e9))
    back = sum(r["lamports"] for r in rows if r["action"].startswith(("spalam", "zamykam")))
    for r in rows:
        print(f"{r['mint'][:8]}…  tokeny {r['amount']:>20}  wartosc {r.get('value', 0) / 1e9:.6f} SOL  kaucja {r['lamports'] / 1e9:.6f} SOL  -> {r['action']}")
    print(f"do odzyskania: {back / 1e9:.6f} SOL")
    if not a.execute:
        print("to tylko plan - uruchom z --execute, zeby wykonac")
        return
    got = 0
    for r in rows:
        if not r["action"].startswith(("spalam", "zamykam")):
            continue
        bh, _ = ex.rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        bh = ((bh or {}).get("value") or {}).get("blockhash") if isinstance(bh, dict) else None
        if not bh:
            print(f"{r['mint'][:8]}…  brak blockhash - pomijam")
            continue
        res = ex.send(sign_tx(burn_close_tx(ex.pubkey, r["account"], r["mint"], r["program"], r["amount"], bh), ex.key))
        print(f"{r['mint'][:8]}…  {'OK ' + res['sig'] if res['ok'] else 'BLAD: ' + str(res.get('error'))}")
        if res["ok"]:
            got += r["lamports"]
    print(f"odzyskano: {got / 1e9:.6f} SOL")


if __name__ == "__main__":
    main()
