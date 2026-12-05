import json

import pyarrow.parquet as pq

from helpers import b58, create_raw, curve_after, key, log_line, trade_raw
from src.data.events import curve_mc_sol, curve_progress, decode_create, decode_trade, events_from_logs
from src.data.live_collector import Collector


def test_decode_trade_and_create():
    mint, user, cr = key(), key(), key()
    vs, vt, rt = curve_after(2 * 10 ** 9)
    e = decode_trade(trade_raw(mint, user, True, 2 * 10 ** 9, 60_000 * 10 ** 6, 1_700_000_000, vs, vt, rt, cr))
    assert e["mint"] == b58(mint) and e["user"] == b58(user) and e["is_buy"] and e["creator"] == b58(cr)
    assert e["vsr"] == vs and e["vtr"] == vt and e["rtr"] == rt and e["ts"] == 1_700_000_000
    assert 27 < curve_mc_sol(30 * 10 ** 9, 1_073_000_000 * 10 ** 6) < 29  # MC na starcie ~28 SOL
    assert 0 < curve_progress(rt) < 0.1
    c = decode_create(create_raw("Penis", "P=NIS", "https://ipfs.io/ipfs/Qm1", mint, key(), user, cr, 1_700_000_001))
    assert c["symbol"] == "P=NIS" and c["mint"] == b58(mint) and c["creator"] == b58(cr) and c["ts"] == 1_700_000_001


def test_events_from_logs_ignores_noise():
    mint, user = key(), key()
    vs, vt, rt = curve_after(10 ** 9)
    logs = ["Program log: Instruction: Buy", log_line(trade_raw(mint, user, True, 10 ** 9, 1, 1, vs, vt, rt)), "Program data: !!!",
            log_line(b"\x01" * 50)]
    ev = events_from_logs(logs)
    assert len(ev) == 1 and ev[0]["kind"] == "trade"


def test_collector_writes_parquet_and_summary(tmp_path):
    clk = [1_700_000_000.0]
    col = Collector(tmp_path / "ml", tmp_path, flush_s=60, clock=lambda: clk[0])
    mint, user, cr = key(), key(), key()
    col.on_message(1000)
    col.on_tx(100, "sigC", None, [log_line(create_raw("A", "A", "ipfs://Qm", mint, key(), user, cr, 1))], 1_700_000_000_000)
    for i in range(3):
        vs, vt, rt = curve_after((i + 1) * 10 ** 9)
        col.on_tx(100 + i, f"sig{i}", None, [log_line(trade_raw(mint, key(), True, 10 ** 9, 10 ** 6, 1, vs, vt, rt))], 1_700_000_000_500)
    col.on_tx(105, "sigE", {"InstructionError": [0, "x"]}, [], 1)
    clk[0] += 61
    col.flush()
    t = pq.read_table(next((tmp_path / "ml" / "trades").rglob("*.parquet"))).to_pylist()
    assert [r["slot"] for r in t] == [100, 101, 102] and t[0]["mint"] == b58(mint)
    k = pq.read_table(next((tmp_path / "ml" / "tokens").rglob("*.parquet"))).to_pylist()
    assert k[0]["uri"] == "ipfs://Qm" and k[0]["src"] == "helius"
    s = json.loads((tmp_path / "ml_live_summary.json").read_text())
    assert s["trades"] == 3 and s["creates"] == 1 and s["tx_err"] == 1 and s["rows"]["trades"] == 3


def test_collector_pumpportal_migration(tmp_path):
    col = Collector(tmp_path / "ml", None, flush_s=0)
    col.on_pumpportal({"txType": "migrate", "mint": "M1", "signature": "s", "pool": "pump-amm"}, 5)
    col.on_pumpportal({"txType": "create", "mint": "M2", "name": "x", "symbol": "X", "uri": "u"}, 6)
    col.flush(force=True)
    assert pq.read_table(next((tmp_path / "ml" / "migrations").rglob("*.parquet"))).to_pylist()[0]["mint"] == "M1"
    assert pq.read_table(next((tmp_path / "ml" / "tokens").rglob("*.parquet"))).to_pylist()[0]["src"] == "pumpportal"
