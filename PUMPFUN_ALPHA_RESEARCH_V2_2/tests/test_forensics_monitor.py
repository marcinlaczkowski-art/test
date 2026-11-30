"""forensics_monitor: create, bundel w slocie create, rozsylanie tokenow, fundator, punktacja, wybicie martwego tokena."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.forensics_monitor import (PUMP_PROGRAM, analyze_early, first_funder, is_revival,  # noqa: E402
                                     parse_create, score_launch)

MINT, CREATOR, CURVE = "MINTxpump", "CREATOR", "CURVE"


def _tx(signer, slot, deltas=(), logs=("Instruction: Buy",), transfers=(), balances=None):
    """deltas: [(owner, zmiana tokena)]; transfers: [(src, dst, sol)]; balances: (pre, post) SOL podpisujacego."""
    pre = [{"mint": MINT, "owner": o, "uiTokenAmount": {"uiAmount": max(-v, 0.0)}} for o, v in deltas]
    post = [{"mint": MINT, "owner": o, "uiTokenAmount": {"uiAmount": max(v, 0.0)}} for o, v in deltas]
    ins = [{"parsed": {"type": "transfer", "info": {"source": s, "destination": d, "lamports": int(sol * 1e9)}}}
           for s, d, sol in transfers]
    pb, qb = balances or ([0, 0], [0, 0])
    return {"slot": slot, "blockTime": 1000 + slot,
            "meta": {"err": None, "logMessages": [f"Program {PUMP_PROGRAM} invoke [1]", *logs],
                     "preTokenBalances": pre, "postTokenBalances": post, "preBalances": pb, "postBalances": qb,
                     "innerInstructions": []},
            "transaction": {"message": {"accountKeys": [{"pubkey": signer}, {"pubkey": "X"}], "instructions": ins}}}


def test_parse_create():
    tx = _tx(CREATOR, 100, [(CURVE, 0.9653e9), (CREATOR, 0.0347e9)], logs=("Instruction: Create",))
    L = parse_create(tx)
    assert L["mint"] == MINT and L["creator"] == CREATOR and L["curve"] == CURVE and L["slot"] == 100
    assert abs(L["dev_pct"] - 3.47) < 0.01
    assert parse_create(_tx(CREATOR, 100, [(CURVE, 1e6)])) is None  # zwykly zakup to nie create


def test_bundle_and_dispersal_like_si():
    """Przypadek SI: 3 tx w slocie create kupuja ~40% (jedna podpisana przez 6 portfeli), slot +1 rozsylanie na nowe adresy."""
    L = {"mint": MINT, "creator": CREATOR, "slot": 100, "curve": CURVE}
    txs = [
        _tx("W1", 100, [("W1", 0.0464e9), ("W2", 0.0382e9), ("W3", 0.0488e9), ("W4", 0.0649e9), ("W5", 0.0403e9),
                        ("W6", 0.0287e9), (CURVE, -0.2673e9)]),
        _tx("W7", 100, [("W7", 0.0612e9), ("W8", 0.027e9), (CURVE, -0.0882e9)]),
        _tx("W9", 100, [("W9", 0.044e9), (CURVE, -0.044e9)]),
        # slot +1: W1 rozsyla 4.64% na 6 nowych adresow (bez Buy/Sell)
        _tx("W1", 101, [("W1", -0.0464e9)] + [(f"R{i}", 0.0464e9 / 6) for i in range(6)], logs=("Instruction: Transfer",)),
        # slot +1: zwykly zakup kogos z zewnatrz - nie liczy sie do bundla ani rozsylania
        _tx("Z", 101, [("Z", 0.001e9), (CURVE, -0.001e9)]),
    ]
    e = analyze_early(L, txs)
    assert e["bundle_n"] == 9 and abs(e["bundle_pct"] - 39.95) < 0.01
    assert e["co_signed_tx"] == 2
    assert e["dispersal_from_n"] == 1 and e["dispersal_recipients_n"] == 6 and abs(e["dispersed_pct"] - 4.64) < 0.01
    pts, why = score_launch(e, {"funded_by_creator": 0, "shared_funder_n": 0, "fresh_n": 9})
    assert pts == 5 + 1 + 4 + 1 and len(why) == 4


def test_clean_launch_scores_zero():
    L = {"mint": MINT, "creator": CREATOR, "slot": 100, "curve": CURVE}
    e = analyze_early(L, [_tx("A", 104, [("A", 0.01e9), (CURVE, -0.01e9)])])
    assert e["bundle_pct"] == 0 and score_launch(e, None) == (0, [])


def test_first_funder_skips_dust_and_self():
    dust = _tx("SPAM", 1, transfers=[("SPAM", "NEW", 0.001)], balances=([0, 0], [0, 1_000_000]))
    dust["transaction"]["message"]["accountKeys"] = [{"pubkey": "SPAM"}, {"pubkey": "NEW"}]
    fund = _tx("HUB", 2, transfers=[("HUB", "NEW", 1.473)], balances=([0, 0], [0, 1_473_000_000]))
    fund["transaction"]["message"]["accountKeys"] = [{"pubkey": "HUB"}, {"pubkey": "NEW"}]
    f = first_funder([], [dust, fund], "NEW")
    assert f["funder"] == "HUB" and f["sol"] == 1.473


def test_funding_points():
    e = {"bundle_pct": 15.2, "co_signed_tx": 1, "dispersal_recipients_n": 0, "dispersed_pct": 0}
    pts, why = score_launch(e, {"funded_by_creator": 4, "shared_funder_n": 0, "fresh_n": 0})
    assert pts == 3 + 1 + 3 and any("tworca" in w for w in why)


def test_revival_rule_like_winston():
    dead = [3, 0, 1, 0, 0, 2, 0, 1]
    assert is_revival(80, 11500, dead, 12, 300, 200)
    assert not is_revival(2, 11500, dead, 12, 300, 200)            # mloda pula - zwykly start, nie wybicie
    assert not is_revival(80, 120, dead, 12, 300, 200)             # za maly wzrost
    assert not is_revival(80, 11500, [5000, 4000, 6000], 12, 300, 200)  # token nie byl martwy
