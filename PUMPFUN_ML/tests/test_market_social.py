import json
from types import SimpleNamespace

import pyarrow.parquet as pq

from src.data.market_collector import Market, parser as mparser
from src.data.social_collector import Social, meta_urls, parser as sparser
from src.data.store import PartWriter


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_market_boards_popular_and_candles(tmp_path):
    clk = Clock(1_765_000_000.0)
    urls = []

    def get(u):
        urls.append(u)
        if "/coins/boards/trending" in u:
            return {"coins": [{"mint": "NIO", "chain_id": "solana:x", "symbol": "NIO", "usd_market_cap": 1.1e6,
                               "created_timestamp": (clk.t - 30 * 86400) * 1000, "holder_count": 21949}]}
        if "/coins/boards/" in u:
            return {"coins": []}
        if "/candles/" in u:
            return [{"openTimeMs": int(clk.t - 60 * i) * 1000, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volumeUsd": 10}
                    for i in range(1, 4)]
        return None
    a = mparser().parse_args(["--flush-s", "0", "--rps", "100"])
    m = Market(tmp_path / "ml", tmp_path, a, get=get, clock=clk, sleep=clk.sleep)
    m.step()
    m.step()  # drugi raz nie dopisuje juz do "popular"
    pop = pq.read_table(next((tmp_path / "ml" / "popular").rglob("*.parquet"))).to_pylist()
    assert len(pop) == 1 and pop[0]["mint"] == "NIO" and pop[0]["age_h"] > 700
    c = [r for f in (tmp_path / "ml" / "candles").rglob("*.parquet") for r in pq.read_table(f).to_pylist()]
    assert len(c) == 3 and c[0]["h"] == 2
    b = pq.read_table(next((tmp_path / "ml" / "boards").rglob("*.parquet"))).to_pylist()
    assert b[0]["holder_count"] == 21949
    assert json.loads((tmp_path / "ml_market_summary.json").read_text())["popular_new"] == 1


def test_meta_urls():
    assert meta_urls("ipfs://Qm1")[0] == "https://ipfs.io/ipfs/Qm1"
    assert meta_urls("https://x.mypinata.cloud/ipfs/Qm2")[0].startswith("https://x.mypinata")
    assert meta_urls(None) == [] and meta_urls("ar://zz") == []


def test_social_meta_and_no_fake_data_without_keys(tmp_path, monkeypatch):
    import pyarrow as pa
    for k in ("X_BEARER_TOKEN", "REDDIT_CLIENT_ID", "TELEGRAM_API_ID", "PUMPFUN_REPLIES_URL"):
        monkeypatch.delenv(k, raising=False)
    clk = Clock(1_765_000_000.0)
    sch = pa.schema([("mint", pa.string()), ("uri", pa.string()), ("recv_ms", pa.int64()), ("symbol", pa.string())])
    w = PartWriter(tmp_path / "ml", "tokens", sch, clk)
    w.add({"mint": "M", "uri": "ipfs://Qm", "recv_ms": int(clk.t * 1000), "symbol": "M"})
    w.flush()
    a = sparser().parse_args(["--flush-s", "0", "--interval", "5"])
    s = Social(tmp_path / "ml", tmp_path, a, fetch=lambda u: {"description": "to the moon", "twitter": "https://x.com/m"},
               clock=clk, sleep=clk.sleep)
    assert s.adapters == []
    s.step()
    r = pq.read_table(next((tmp_path / "ml" / "social_meta").rglob("*.parquet"))).to_pylist()[0]
    assert r["ok"] and r["twitter"] == "https://x.com/m"
    assert not (tmp_path / "ml" / "social_signals").exists()
    m = Social(tmp_path / "ml2", None, SimpleNamespace(**{**vars(a), "mock": True}), fetch=lambda u: {}, clock=clk, sleep=clk.sleep)
    assert [x.name for x in m.adapters] == ["mock"]
