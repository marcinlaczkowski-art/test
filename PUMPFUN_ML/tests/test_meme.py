import base64
import io
import json

import pyarrow.parquet as pq
from PIL import Image

from src.data.meme_collector import INIT_REAL_TOKENS_RAW, Meme, dhash, hamming, norm, parser


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def png(seed):
    im = Image.new("L", (64, 64))
    im.putdata([((x * (seed + 3) + y * (7 - seed)) * 37) % 256 for y in range(64) for x in range(64)])
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def curve_acc(progress, complete=False):
    rt = int(INIT_REAL_TOKENS_RAW * (1 - progress))
    raw = bytes(24) + rt.to_bytes(8, "little") + bytes(16) + bytes([1 if complete else 0]) + bytes(100)
    return {"data": [base64.b64encode(raw).decode(), "base64"]}


def rows(root, table):
    fs = sorted((root / table).rglob("*.parquet"))
    return [r for f in fs for r in pq.read_table(f).to_pylist()]


def test_norm_and_dhash():
    assert norm(" Pepe-Coin! ") == "pepecoin" == norm("PEPE coin")
    assert norm("猫猫") == "猫猫" and norm("$$$") is None
    a, b = dhash(png(1)), dhash(png(1))
    assert a == b and hamming(a, dhash(png(4))) > 6
    assert dhash(b"not an image") is None


def test_copies_counted_only_from_earlier_starts_and_hot_cluster_leader(tmp_path):
    clk = Clock(1_796_470_000.0)
    feed = []
    imgs = {}

    def get(u):
        if "/new_tokens" in u:
            since = float(u.split("since=")[1])
            return {"tokens": [t for t in feed if t["ts"] > since]}
        return []

    def get_bytes(u):
        mint = u.split("/coin-image/")[1].split("?")[0]
        return (200, imgs[mint]) if mint in imgs else (404, b"")

    prog = {"C1": 0.2, "C2": 0.65, "C3": 0.4}

    def rpc(method, params):
        assert method == "getMultipleAccounts"
        return {"value": [curve_acc(prog.get(c, 0.0)) if c else None for c in params[0]]}

    a = parser().parse_args(["--out", str(tmp_path / "ml"), "--summary-dir", str(tmp_path), "--interval", "5", "--img-delay-s", "0"])
    m = Meme(tmp_path / "ml", tmp_path, a, get=get, get_bytes=get_bytes, rpc=rpc, clock=clk, sleep=clk.sleep)

    def start(mint, sym, name, img_seed, curve):
        feed.append({"mint": mint, "ts": clk.t, "name": name, "symbol": sym, "uri": "u", "creator": "W", "curve": curve, "sol": 1.0})
        imgs[mint] = png(img_seed)

    start("M1", "PEPE", "Pepe Coin", 1, "C1")
    m.step()
    clk.t += 120
    start("M2", "pepe", "PEPE coin", 1, "C2")
    m.step()
    clk.t += 120
    start("M3", "PEPE!", "other", 1, "C3")
    start("X1", "CAT", "Cat", 4, "CX")
    m.step()
    clk.t += 61
    m.step()
    m.flush()
    t = {r["mint"]: r for r in rows(tmp_path / "ml", "meme_tokens")}
    assert t["M1"]["sym_30m"] == 0 and t["M2"]["sym_30m"] == 1 and t["M3"]["sym_30m"] == 2  # tylko wczesniejsze starty
    assert t["M2"]["name_30m"] == 1 and t["M3"]["name_30m"] == 0
    assert t["M3"]["img_30m"] == 2 and t["M3"]["img_root"] == "M1" and t["X1"]["img_30m"] == 0
    assert t["M2"]["sym_first_ms"] == t["M1"]["recv_ms"]
    hot = {(r["kind"], r["key"]): r for r in rows(tmp_path / "ml", "meme_clusters")}
    h = hot[("sym", "pepe")]
    assert h["n_30m"] == 3 and h["leader_mint"] == "M2" and abs(h["leader_progress"] - 0.65) < 1e-6
    assert ("img", "M1") in hot and ("sym", "cat") not in hot
    s = json.loads((tmp_path / "ml_meme_summary.json").read_text(encoding="utf-8"))
    assert s["tokens"] == 4 and s["hot"][0]["n_30m"] == 3


def test_dexscreener_events_once_per_amount(tmp_path):
    clk = Clock(1_796_470_000.0)
    boosts = [{"chainId": "solana", "tokenAddress": "ABCpump", "amount": "10", "totalAmount": "10", "url": "x"},
              {"chainId": "base", "tokenAddress": "0xabc", "amount": "10", "totalAmount": "10"}]

    def get(u):
        if "/new_tokens" in u:
            return {"tokens": []}
        if "token-boosts/latest" in u:
            return boosts
        if "token-profiles" in u:
            return [{"chainId": "solana", "tokenAddress": "ABCpump", "cto": "False"}]
        return []

    a = parser().parse_args(["--out", str(tmp_path / "ml"), "--summary-dir", str(tmp_path), "--img-rps", "0"])
    m = Meme(tmp_path / "ml", tmp_path, a, get=get, get_bytes=lambda u: (404, b""), rpc=lambda *x: None, clock=clk, sleep=clk.sleep)
    m.step()
    clk.t += 61
    m.step()  # te same wpisy - bez duplikatow
    boosts[0] = {**boosts[0], "amount": "30", "totalAmount": "40"}
    clk.t += 61
    m.step()
    m.flush()
    d = rows(tmp_path / "ml", "dex_events")
    assert sorted((r["feed"], r["total_amount"]) for r in d) == [("boost", 10.0), ("boost", 40.0), ("profile", None)]
    assert all(r["pump"] and r["cto"] in (False, None) for r in d)


def test_forensics_primary_source_dedup_and_coverage(tmp_path):
    """Starty z lancucha (forensics_summary.json) + PumpPortal: kazda moneta raz, kopie liczone z obu, pokrycie zrodel."""
    clk = Clock(1_796_470_000.0)
    t0 = clk.t
    fz = tmp_path / "forensics_summary.json"
    launches = [{"mint": f"M{i}pump", "ts": t0 + i, "name": "Dog Coin", "symbol": "DOG", "uri": "u", "creator": "W", "curve": f"C{i}"}
                for i in range(4)]
    launches.append({"mint": "OLDpump", "ts": t0, "creator": "W", "curve": "C"})  # stary zapis bez nazwy - pomijany
    fz.write_text(json.dumps({"launches": launches[::-1]}), encoding="utf-8")
    pp = [{"mint": "M1pump", "ts": t0 + 1.2, "name": "Dog Coin", "symbol": "DOG"},   # to samo co lancuch
          {"mint": "PPpump", "ts": t0 + 5, "name": "Cat", "symbol": "CAT"}]         # tylko PumpPortal

    def get(u):
        if "/new_tokens" in u:
            since = float(u.split("since=")[1])
            return {"tokens": [t for t in pp if t["ts"] > since]}
        return []

    a = parser().parse_args(["--out", str(tmp_path / "ml"), "--summary-dir", str(tmp_path), "--img-rps", "0",
                             "--forensics", str(fz)])
    m = Meme(tmp_path / "ml", tmp_path, a, get=get, get_bytes=lambda u: (404, b""), rpc=lambda *x: None, clock=clk, sleep=clk.sleep)
    clk.t = t0 + 30
    m.step()
    m.step()  # plik bez zmian - nic nowego
    clk.t = t0 + 600
    m.flush()
    r = sorted(rows(tmp_path / "ml", "meme_tokens"), key=lambda x: x["recv_ms"])
    assert [x["mint"] for x in r] == ["M0pump", "M1pump", "M2pump", "M3pump", "PPpump"]
    assert [x["sym_5m"] for x in r[:4]] == [0, 1, 2, 3]
    assert m.st["coverage_60m"] == {"all": 5, "chain": 4, "pumpportal": 2, "both": 1}
    assert json.loads((tmp_path / "ml_meme_summary.json").read_text(encoding="utf-8"))["coverage_60m"]["chain"] == 4


def test_outcomes_horizons_max_and_migration(tmp_path):
    """Kazdy start: odczyty krzywej, wiersz na horyzont 15m/1h/6h/24h, maksimum miedzy horyzontami, chwila migracji."""
    clk = Clock(1_796_470_000.0)
    t0 = clk.t
    st = {"A": (0.05, False), "B": (0.3, False)}

    def acc(progress, complete):
        rt = int(INIT_REAL_TOKENS_RAW * (1 - progress))
        vt, vs = 1_073_000_000 * 10 ** 6, int(30e9 * (1 + 3 * progress))
        raw = bytes(8) + vt.to_bytes(8, "little") + vs.to_bytes(8, "little") + rt.to_bytes(8, "little") + bytes(16) + bytes([complete]) + bytes(100)
        return {"data": [base64.b64encode(raw).decode(), "base64"]}

    calls = []

    def rpc(method, params):
        calls.append(len(params[0]))
        return {"value": [acc(*st[c]) for c in params[0]]}

    feed = [{"mint": "Apump", "ts": t0, "symbol": "A", "curve": "A"}, {"mint": "Bpump", "ts": t0, "symbol": "B", "curve": "B"}]

    def get(u):
        if "/new_tokens" in u:
            since = float(u.split("since=")[1])
            return {"tokens": [t for t in feed if t["ts"] > since]}
        return []

    a = parser().parse_args(["--out", str(tmp_path / "ml"), "--summary-dir", str(tmp_path), "--img-rps", "0"])
    m = Meme(tmp_path / "ml", tmp_path, a, get=get, get_bytes=lambda u: (404, b""), rpc=rpc, clock=clk, sleep=clk.sleep)
    m.step()
    assert set(m.watch) == {"Apump", "Bpump"}
    clk.t = t0 + 600
    st["B"] = (0.8, False)  # szczyt miedzy horyzontami
    m.step()
    clk.t = t0 + 960
    st["B"] = (0.5, False)
    m.step()
    clk.t = t0 + 3700
    st["B"] = (1.0, True)  # migracja
    m.step()
    clk.t = t0 + 5 * 3600
    n_calls = len(calls)
    m.step()  # A martwa (< 10%), B zmigrowana - bez probkowania
    assert len(calls) == n_calls
    clk.t = t0 + 6 * 3600 + 10
    m.step()
    clk.t = t0 + 24 * 3600 + 10
    m.step()
    m.flush()
    assert m.watch == {}
    r = {(x["mint"], x["horizon"]): x for x in rows(tmp_path / "ml", "meme_outcomes")}
    assert len(r) == 8
    b15, b1h, b24 = r[("Bpump", "15m")], r[("Bpump", "1h")], r[("Bpump", "24h")]
    assert b15["progress"] == 0.5 and b15["max_progress"] == 0.8 and not b15["complete"]
    assert b1h["complete"] and b1h["complete_ms"] == int((t0 + 3700) * 1000)
    assert b24["max_progress"] == 1.0 and b24["max_mcap_sol"] > b15["mcap_sol"] > 27
    assert r[("Apump", "24h")]["max_progress"] == 0.05
