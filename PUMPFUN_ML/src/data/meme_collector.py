"""
Memy - sygnaly popularnosci (tylko zapis danych, bez transakcji, bez kluczy):

  * KOPIE NA PUMP.FUN: gdy mem zaczyna krazyc, w ciagu minut powstaje wiele monet z ta sama nazwa / tickerem / obrazkiem.
    Kazdy nowy start (glowne zrodlo: usluga forensics - kazdy create pump.fun z lancucha, nazwa/ticker/uri z CreateEvent,
    plik {summary-dir}/forensics_summary.json; zapas: usluga chainfeed GET /new_tokens <- PumpPortal subscribeNewToken;
    jedna moneta liczona raz, pierwsze zrodlo wygrywa, pokrycie obu zrodel w podsumowaniu) porownujemy
    z wczesniejszymi startami: ten sam ticker, ta sama nazwa (po normalizacji), podobny obrazek (dHash 64 bit z miniatury
    images.pump.fun, odleglosc Hamminga <= --img-dist). Liczniki kopii w oknach 5/30/60 min liczone TYLKO z wczesniejszych
    startow (bez zagladania w przyszlosc); dla obrazka zapisujemy tez chwile, w ktorej skrot byl gotowy (img_ms).
  * GORACE GRUPY (>= --hot-min kopii w 30 min): co --curve-every s postep krzywej wszystkich kopii (RPC getMultipleAccounts,
    1 zapytanie na 100 monet) -> ktora kopia prowadzi, ile zmigrowalo.
  * DEXSCREENER (bez klucza, limit 60 zapytan/min): najnowsze profile tokenow, boosty (platna promocja), top boostow, przejecia
    przez spolecznosc (CTO), reklamy - co --dex-every s, tylko Solana, kazdy wpis raz, z czasem pierwszego zobaczenia.

  * WYNIKI KAZDEGO STARTU (etykiety do analizy): krzywa kazdej monety czytana po 15 min, 1 h, 6 h i 24 h (horyzonty),
    a w pierwszej godzinie (i pozniej, gdy postep >= --outcome-alive) co --outcome-sample-s s - postep, migracja (complete),
    kapitalizacja z rezerw wirtualnych, maksimum postepu / kapitalizacji do danej chwili. getMultipleAccounts po 100 kont.
    Po migracji krzywa juz sie nie zmienia - cena na PumpSwap nie jest tu sledzona (tylko chwila migracji).

Tabele Parquet ({out}/...): meme_tokens, meme_clusters, dex_events, meme_outcomes. Podsumowanie dla strony: {summary-dir}/ml_meme_summary.json.

  python PUMPFUN_ML/src/data/meme_collector.py --out /data/ml --summary-dir /data/paper --feed http://chainfeed:8096
"""
import argparse
import base64
import collections
import io
import json
import os
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.data.store import PartWriter, disk_usage, prune_days, write_summary  # noqa: E402

DEX = "https://api.dexscreener.com"
DEX_FEEDS = (("profile", "/token-profiles/latest/v1"), ("boost", "/token-boosts/latest/v1"), ("boost_top", "/token-boosts/top/v1"),
             ("cto", "/community-takeovers/latest/v1"), ("ad", "/ads/latest/v1"))
IMG = "https://images.pump.fun/coin-image/{mint}?variant=86x86"  # miniatura ok. 3 KB (ipfs.io odpowiada 429)
INIT_REAL_TOKENS_RAW = 793_100_000 * 10 ** 6
WINDOWS = (("5m", 300_000), ("30m", 1_800_000), ("60m", 3_600_000))
HORIZONS = (("15m", 900), ("1h", 3600), ("6h", 21600), ("24h", 86400))
UA = {"User-Agent": "research-client", "accept": "application/json"}


def schemas():
    import pyarrow as pa
    s, i64, f64, b = pa.string(), pa.int64(), pa.float64(), pa.bool_()
    tok = pa.schema([("mint", s), ("recv_ms", i64), ("name", s), ("symbol", s), ("name_key", s), ("sym_key", s), ("uri", s),
                     ("creator", s), ("curve", s), ("sol", f64), ("mcap_sol", f64),
                     ("sym_5m", i64), ("sym_30m", i64), ("sym_60m", i64), ("name_5m", i64), ("name_30m", i64), ("name_60m", i64),
                     ("sym_first_ms", i64), ("name_first_ms", i64),
                     ("img_hash", s), ("img_ms", i64), ("img_status", s), ("img_5m", i64), ("img_30m", i64), ("img_60m", i64),
                     ("img_root", s), ("img_first_ms", i64)])
    clu = pa.schema([("ts_ms", i64), ("kind", s), ("key", s), ("label", s), ("n_5m", i64), ("n_30m", i64), ("n_60m", i64),
                     ("n_total", i64), ("first_ms", i64), ("leader_mint", s), ("leader_symbol", s), ("leader_progress", f64),
                     ("n_complete", i64), ("n_read", i64)])
    dex = pa.schema([("recv_ms", i64), ("feed", s), ("mint", s), ("amount", f64), ("total_amount", f64), ("impressions", f64),
                     ("claim_date", s), ("ad_date", s), ("cto", b), ("pump", b), ("seen_start", b), ("url", s)])
    out = pa.schema([("ts_ms", i64), ("mint", s), ("start_ms", i64), ("horizon", s), ("progress", f64), ("complete", b),
                     ("mcap_sol", f64), ("max_progress", f64), ("max_mcap_sol", f64), ("max_ms", i64), ("complete_ms", i64),
                     ("n_reads", i64), ("status", s)])
    return tok, clu, dex, out


def norm(text):
    """Klucz grupy: NFKC, male litery, tylko litery i cyfry (tez nielacinskie), maks. 32 znaki; pusty -> None."""
    t = "".join(ch for ch in unicodedata.normalize("NFKC", str(text or "")).casefold() if ch.isalnum())[:32]
    return t or None


def dhash(img_bytes):
    """64-bitowy dHash (9x8, odcienie szarosci) -> 16 znakow hex. None, gdy obrazka nie da sie odczytac."""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes)).convert("L").resize((9, 8))
    except Exception:  # noqa: BLE001 - uszkodzony / nieobslugiwany format
        return None
    px = im.tobytes()  # tryb L: 1 bajt na piksel, 9x8
    v = 0
    for r in range(8):
        for c in range(8):
            v = (v << 1) | (1 if px[r * 9 + c] > px[r * 9 + c + 1] else 0)
    return f"{v:016x}"


def hamming(a, b):
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def http_json(url, timeout=15, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={**UA, **({"Content-Type": "application/json"} if body is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return None


def http_bytes(url, timeout=15, max_bytes=500_000):
    req = urllib.request.Request(url, headers={"User-Agent": "research-client"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(max_bytes)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (urllib.error.URLError, OSError, ValueError):
        return None, b""


def num(v):
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


class Counter:
    """Czasy startow per klucz (ostatnie 60 min) -> liczba WCZESNIEJSZYCH startow w oknach; pierwszy start (do 24 h)."""

    def __init__(self):
        self.times = collections.defaultdict(collections.deque)
        self.first = {}
        self.total = collections.Counter()

    def counts(self, key, t_ms):
        if not key:
            return {w: None for w, _ in WINDOWS}, None
        q = self.times[key]
        while q and q[0] < t_ms - WINDOWS[-1][1]:
            q.popleft()
        return {w: sum(1 for x in q if t_ms - span <= x < t_ms) for w, span in WINDOWS}, self.first.get(key)

    def add(self, key, t_ms):
        if key:
            self.times[key].append(t_ms)
            self.first[key] = min(self.first.get(key, t_ms), t_ms)  # zrodla moga dostarczac nie po kolei
            self.total[key] += 1

    def prune(self, now_ms, keep_ms=86_400_000):
        for k in [k for k, q in self.times.items() if not q or q[-1] < now_ms - WINDOWS[-1][1]]:
            del self.times[k]
        for k in [k for k, t in self.first.items() if t < now_ms - keep_ms and k not in self.times]:
            self.first.pop(k, None)
            self.total.pop(k, None)


class Meme:
    def __init__(self, out, summary_dir, a, get=None, get_bytes=None, rpc=None, clock=time.time, sleep=time.sleep):
        self.out, self.summary_dir, self.a, self.clock, self.sleep = Path(out), summary_dir, a, clock, sleep
        self.get = get or http_json
        self.get_bytes = get_bytes or http_bytes
        self.rpc_url = os.environ.get("SOLANA_RPC") or ""
        self.rpc = rpc or self._rpc
        t, c, d, o = schemas()
        self.w = {"tokens": PartWriter(out, "meme_tokens", t, clock), "clusters": PartWriter(out, "meme_clusters", c, clock),
                  "dex": PartWriter(out, "dex_events", d, clock), "outcomes": PartWriter(out, "meme_outcomes", o, clock)}
        self.watch = {}  # mint -> stan sledzenia wyniku (krzywa, horyzonty, maksima)
        self.watch_path = self.out / "meme_watch.json"
        try:
            self.watch = json.loads(self.watch_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        self.sym, self.name = Counter(), Counter()
        self.img = collections.deque()  # (recv_ms, hash, mint, root) - ostatnie --img-keep-h h
        self.img_root_first = {}  # root mint -> pierwszy start z tym obrazkiem
        self.img_times = collections.defaultdict(collections.deque)  # root -> czasy startow (60 min)
        self.pending = collections.deque()  # starty czekajace na obrazek: (row, tries, due)
        self.members = collections.defaultdict(dict)  # "kind:key" -> {mint: {"curve", "symbol", "recv_ms"}}
        self.labels = {}
        self.dex_seen = {}  # (feed, mint, amount/date) -> czas
        self.mint_seen = {}  # mint -> recv_ms (starty z ostatnich 24 h, do laczenia z DexScreener)
        self.since = 0.0
        self.src = {}  # mint -> [recv_ms, maska zrodel: 1 = lancuch (forensics), 2 = PumpPortal]
        self.fz_mtime = 0.0
        self.last = {"dex": 0.0, "curve": 0.0, "flush": clock(), "outcome": 0.0}
        self.st = {"started": int(clock()), "tokens": 0, "img_ok": 0, "img_fail": 0, "img_dropped": 0, "dex_new": 0,
                   "feed_errors": 0, "fz_errors": 0, "rpc_calls": 0, "errors": 0, "coverage_60m": {}, "outcome_rows": 0,
                   "outcome_rpc": 0, "watching": 0}
        self.hot = []
        self.dex_last = collections.deque(maxlen=30)

    # ---------------------------------------------------------------- RPC
    def _rpc(self, method, params):
        if not self.rpc_url:
            return None
        j = http_json(self.rpc_url, body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=20)
        return (j or {}).get("result")

    # ---------------------------------------------------------------- starty
    def poll_starts(self):
        j = self.get(f"{self.a.feed}/new_tokens?since={self.since}")
        if not isinstance(j, dict):
            self.st["feed_errors"] += 1
            return
        for t in j.get("tokens") or []:
            self.since = max(self.since, float(t.get("ts") or 0))
            self.on_start(t, 2)

    def poll_forensics(self):
        """Glowne zrodlo: launche uslugi forensics (z lancucha, ok. 20 s po create; ostatnie ~600 = ok. 30 min)."""
        if not self.a.forensics:
            return
        p = Path(self.a.forensics)
        try:
            m = p.stat().st_mtime
            if m == self.fz_mtime:
                return
            launches = json.loads(p.read_text(encoding="utf-8")).get("launches") or []
            self.fz_mtime = m
        except (OSError, ValueError):
            self.st["fz_errors"] += 1
            return
        for L in sorted(launches, key=lambda x: x.get("ts") or 0):
            if "symbol" in L or "name" in L:
                self.on_start({"mint": L.get("mint"), "ts": L.get("ts"), "name": L.get("name"), "symbol": L.get("symbol"),
                               "uri": L.get("uri"), "creator": L.get("creator"), "curve": L.get("curve")}, 1)

    def on_start(self, t, src=0):
        mint = t.get("mint")
        if not mint:
            return
        if mint in self.mint_seen:
            if mint in self.src:
                self.src[mint][1] |= src
            return
        recv_ms = int(float(t.get("ts") or self.clock()) * 1000)
        self.src[mint] = [recv_ms, src]
        sk, nk = norm(t.get("symbol")), norm(t.get("name"))
        cs, fs = self.sym.counts(sk, recv_ms)
        cn, fn = self.name.counts(nk, recv_ms)
        self.sym.add(sk, recv_ms)
        self.name.add(nk, recv_ms)
        self.mint_seen[mint] = recv_ms
        self.st["tokens"] += 1
        row = {"mint": mint, "recv_ms": recv_ms, "name": (t.get("name") or "")[:64] or None, "symbol": (t.get("symbol") or "")[:32] or None,
               "name_key": nk, "sym_key": sk, "uri": (t.get("uri") or "")[:200] or None, "creator": t.get("creator"), "curve": t.get("curve"),
               "sol": num(t.get("sol")), "mcap_sol": num(t.get("mcap_sol")),
               "sym_5m": cs["5m"], "sym_30m": cs["30m"], "sym_60m": cs["60m"], "name_5m": cn["5m"], "name_30m": cn["30m"],
               "name_60m": cn["60m"], "sym_first_ms": fs, "name_first_ms": fn}
        if t.get("curve"):
            self.watch[mint] = {"curve": t["curve"], "start_ms": recv_ms, "h": 0, "last_ms": 0, "max_p": 0.0, "max_mc": 0.0,
                                "max_ms": None, "complete_ms": None, "n": 0}
        info = {"curve": t.get("curve"), "symbol": row["symbol"], "recv_ms": recv_ms}
        for kind, key, label in (("sym", sk, row["symbol"]), ("name", nk, row["name"])):
            if key:
                self.members[f"{kind}:{key}"][mint] = info
                self.labels.setdefault(f"{kind}:{key}", label)
        if self.a.img_rps > 0:
            self.pending.append([row, 0, self.clock() + self.a.img_delay_s])
        else:
            self.finish(row, None, "off")

    # ---------------------------------------------------------------- obrazki
    def images(self):
        """Miniatury z images.pump.fun (maks. --img-rps/s); starty starsze niz --img-max-age-s bez obrazka (img_status=late)."""
        budget = max(1, int(self.a.img_rps * self.a.interval))
        now = self.clock()
        while self.pending and budget > 0:
            row, tries, due = self.pending[0]
            if due > now:
                break
            self.pending.popleft()
            if now - row["recv_ms"] / 1000 > self.a.img_max_age_s:
                self.st["img_dropped"] += 1
                self.finish(row, None, "late")
                continue
            budget -= 1  # tempo: --img-rps srednio (paczka co --interval s)
            code, data = self.get_bytes(IMG.format(mint=row["mint"]))
            h = dhash(data) if code == 200 and data else None
            if h:
                self.st["img_ok"] += 1
                self.finish(row, h, "ok")
            elif tries + 1 < 3:  # obrazek bywa gotowy dopiero po kilkudziesieciu s
                self.pending.append([row, tries + 1, self.clock() + 30])
            else:
                self.st["img_fail"] += 1
                self.finish(row, None, f"http_{code}" if code else "error")

    def finish(self, row, h, status):
        now_ms = int(self.clock() * 1000)
        row.update(img_hash=h, img_status=status, img_ms=now_ms if h else None, img_5m=None, img_30m=None, img_60m=None,
                   img_root=None, img_first_ms=None)
        if h:
            keep = now_ms - int(self.a.img_keep_h * 3_600_000)
            while self.img and self.img[0][0] < keep:
                self.img.popleft()
            root = None
            for t_ms, h2, _m, r2 in self.img:  # tylko wczesniejsze starty
                if t_ms < row["recv_ms"] and hamming(h, h2) <= self.a.img_dist:
                    root = r2
                    break
            root = root or row["mint"]
            q = self.img_times[root]
            while q and q[0] < row["recv_ms"] - WINDOWS[-1][1]:
                q.popleft()
            for w, span in WINDOWS:
                row[f"img_{w}"] = sum(1 for x in q if row["recv_ms"] - span <= x < row["recv_ms"])
            q.append(row["recv_ms"])
            self.img.append((row["recv_ms"], h, row["mint"], root))
            self.img_root_first[root] = min(self.img_root_first.get(root, row["recv_ms"]), row["recv_ms"])
            row["img_root"], row["img_first_ms"] = root, self.img_root_first[root]
            self.members[f"img:{root}"][row["mint"]] = {"curve": row["curve"], "symbol": row["symbol"], "recv_ms": row["recv_ms"]}
            self.labels.setdefault(f"img:{root}", f"obrazek jak {row['symbol'] or row['mint'][:6]}")
        self.w["tokens"].add(row)

    # ---------------------------------------------------------------- gorace grupy
    def clusters(self):
        now = self.clock()
        if now - self.last["curve"] < self.a.curve_every:
            return
        self.last["curve"] = now
        now_ms = int(now * 1000)
        hot = []
        for key, mem in list(self.members.items()):
            mem2 = {m: v for m, v in mem.items() if v["recv_ms"] >= now_ms - 86_400_000}
            if not mem2:
                del self.members[key]
                continue
            self.members[key] = mem2
            times = sorted(v["recv_ms"] for v in mem2.values())
            n = {w: sum(1 for x in times if x >= now_ms - span) for w, span in WINDOWS}
            if n["30m"] >= self.a.hot_min:
                hot.append((key, mem2, n, times[0]))
        hot.sort(key=lambda x: -x[2]["30m"])
        hot = hot[: self.a.hot_max]
        curves = {}
        want = list(dict.fromkeys(m for _k, mem, _n, _f in hot for m, v in mem.items() if v.get("curve")))[: self.a.max_curves]
        for i in range(0, len(want), 100):
            part = want[i:i + 100]
            res = self.rpc("getMultipleAccounts", [[self.members_curve(m, hot) for m in part], {"encoding": "base64"}])
            self.st["rpc_calls"] += 1
            for m, acc in zip(part, (res or {}).get("value") or []):
                curves[m] = decode_progress(acc)
        out = []
        for key, mem, n, first in hot:
            kind, k = key.split(":", 1)
            read = {m: curves[m] for m in mem if curves.get(m)}
            lead = max(read.items(), key=lambda kv: kv[1]["progress"], default=(None, None))
            row = {"ts_ms": now_ms, "kind": kind, "key": k, "label": self.labels.get(key), "n_5m": n["5m"], "n_30m": n["30m"],
                   "n_60m": n["60m"], "n_total": len(mem), "first_ms": first, "leader_mint": lead[0],
                   "leader_symbol": (mem.get(lead[0]) or {}).get("symbol") if lead[0] else None,
                   "leader_progress": round(lead[1]["progress"], 4) if lead[1] else None,
                   "n_complete": sum(1 for v in read.values() if v["complete"]), "n_read": len(read)}
            self.w["clusters"].add(row)
            out.append(row)
        self.hot = out

    # ---------------------------------------------------------------- wyniki startow
    def outcomes(self):
        now = self.clock()
        if now - self.last["outcome"] < self.a.outcome_every:
            return
        self.last["outcome"] = now
        now_ms = int(now * 1000)
        due = []
        for m, w in self.watch.items():
            age_s = (now_ms - w["start_ms"]) / 1000
            horizon_due = w["h"] < len(HORIZONS) and age_s >= HORIZONS[w["h"]][1]
            alive = w["complete_ms"] is None and (age_s < 3600 or w["max_p"] >= self.a.outcome_alive)
            sample_due = alive and now_ms - w["last_ms"] >= self.a.outcome_sample_s * 1000
            if horizon_due or sample_due:
                due.append(m)
        for i in range(0, len(due), 100):
            part = due[i:i + 100]
            res = self.rpc("getMultipleAccounts", [[self.watch[m]["curve"] for m in part], {"encoding": "base64"}])
            self.st["outcome_rpc"] += 1
            if not isinstance(res, dict):
                continue  # blad RPC - sprobujemy w nastepnym cyklu
            for m, acc in zip(part, res.get("value") or []):
                self.outcome_read(m, decode_curve(acc), now_ms)
        for m in [m for m, w in self.watch.items() if w["h"] >= len(HORIZONS) or now_ms - w["start_ms"] > 90_000_000]:
            del self.watch[m]
        self.st["watching"] = len(self.watch)

    def outcome_read(self, mint, cv, now_ms):
        w = self.watch[mint]
        w["last_ms"], w["n"] = now_ms, w["n"] + 1
        if cv:
            if cv["progress"] > w["max_p"]:
                w["max_p"] = cv["progress"]
            if cv["mcap_sol"] is not None and cv["mcap_sol"] > w["max_mc"]:
                w["max_mc"], w["max_ms"] = cv["mcap_sol"], now_ms
            if cv["complete"] and w["complete_ms"] is None:
                w["complete_ms"] = now_ms
        age_s = (now_ms - w["start_ms"]) / 1000
        while w["h"] < len(HORIZONS) and age_s >= HORIZONS[w["h"]][1]:
            name = HORIZONS[w["h"]][0]
            w["h"] += 1
            self.w["outcomes"].add({"ts_ms": now_ms, "mint": mint, "start_ms": w["start_ms"], "horizon": name,
                                    "progress": round(cv["progress"], 4) if cv else None, "complete": cv["complete"] if cv else None,
                                    "mcap_sol": cv["mcap_sol"] if cv else None, "max_progress": round(w["max_p"], 4),
                                    "max_mcap_sol": w["max_mc"] or None, "max_ms": w["max_ms"], "complete_ms": w["complete_ms"],
                                    "n_reads": w["n"], "status": "ok" if cv else "missing"})
            self.st["outcome_rows"] += 1

    @staticmethod
    def members_curve(mint, hot):
        for _k, mem, _n, _f in hot:
            if mint in mem and mem[mint].get("curve"):
                return mem[mint]["curve"]
        return None

    # ---------------------------------------------------------------- DexScreener
    def dex(self):
        now = self.clock()
        if now - self.last["dex"] < self.a.dex_every:
            return
        self.last["dex"] = now
        now_ms = int(now * 1000)
        for feed, path in DEX_FEEDS:
            j = self.get(DEX + path)
            items = j if isinstance(j, list) else []
            for x in items:
                if not isinstance(x, dict) or x.get("chainId") != "solana" or not x.get("tokenAddress"):
                    continue
                mint = x["tokenAddress"]
                key = (feed, mint, str(x.get("totalAmount") or x.get("amount") or x.get("claimDate") or x.get("date") or ""))
                if key in self.dex_seen:
                    continue
                self.dex_seen[key] = now
                cto = x.get("cto")
                row = {"recv_ms": now_ms, "feed": feed, "mint": mint, "amount": num(x.get("amount")), "total_amount": num(x.get("totalAmount")),
                       "impressions": num(x.get("impressions")), "claim_date": x.get("claimDate"), "ad_date": x.get("date"),
                       "cto": (str(cto).lower() == "true") if cto is not None else None, "pump": mint.endswith("pump"),
                       "seen_start": mint in self.mint_seen, "url": (x.get("url") or "")[:200]}
                self.w["dex"].add(row)
                self.st["dex_new"] += 1
                self.dex_last.appendleft(row)
        cut = now - 7 * 86400
        if len(self.dex_seen) > 50_000:
            self.dex_seen = {k: t for k, t in self.dex_seen.items() if t >= cut}

    # ---------------------------------------------------------------- petla
    def step(self):
        self.poll_forensics()
        self.poll_starts()
        self.images()
        self.clusters()
        self.outcomes()
        self.dex()
        now = self.clock()
        if now - self.last["flush"] >= self.a.flush_s:
            self.flush()

    def flush(self):
        now = self.clock()
        self.last["flush"] = now
        for w in self.w.values():
            try:
                w.flush()
            except Exception as e:  # noqa: BLE001
                self.st["errors"] += 1
                print(f"meme_collector: zapis {w.table}: {type(e).__name__}: {e}", flush=True)
        now_ms = int(now * 1000)
        self.sym.prune(now_ms)
        self.name.prune(now_ms)
        self.mint_seen = {m: t for m, t in self.mint_seen.items() if t >= now_ms - 86_400_000}
        self.src = {m: v for m, v in self.src.items() if v[0] >= now_ms - 7_200_000}
        self.st["coverage_60m"] = self.coverage(now_ms)
        self.img_root_first = {r: t for r, t in self.img_root_first.items() if t >= now_ms - 86_400_000 or r in self.img_times}
        for r in [r for r, q in self.img_times.items() if not q or q[-1] < now_ms - WINDOWS[-1][1]]:
            del self.img_times[r]
        prune_days(self.out / "meme_tokens", self.a.keep_days, now)
        prune_days(self.out / "meme_clusters", self.a.keep_days, now)
        prune_days(self.out / "dex_events", self.a.keep_days, now)
        prune_days(self.out / "meme_outcomes", self.a.keep_days, now)
        try:
            self.out.mkdir(parents=True, exist_ok=True)
            tmp = self.watch_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.watch), encoding="utf-8")
            os.replace(tmp, self.watch_path)
        except OSError as e:
            self.st["errors"] += 1
            print(f"meme_collector: zapis sledzenia: {e}", flush=True)
        if self.summary_dir:
            write_summary(self.summary_dir, "meme", {**self.st, "pending_img": len(self.pending), "hot": self.hot[:20],
                                                     "dex_last": list(self.dex_last)[:20], "disk": disk_usage(self.out)})

    def coverage(self, now_ms):
        """Starty z 60 min (pomijamy ostatnie 2 min - drugie zrodlo moze sie spozniac): ile widzial lancuch, PumpPortal, oba."""
        v = [m for t, m in self.src.values() if now_ms - 3_600_000 <= t < now_ms - 120_000]
        return {"all": len(v), "chain": sum(1 for m in v if m & 1), "pumpportal": sum(1 for m in v if m & 2),
                "both": sum(1 for m in v if m == 3)}

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:  # noqa: BLE001
                self.st["errors"] += 1
                print(f"meme_collector: {type(e).__name__}: {e}", flush=True)
            self.sleep(self.a.interval)


def decode_curve(acc):
    """Konto krzywej pump.fun -> postep, complete i kapitalizacja (w walucie krzywej, zwykle SOL) z rezerw wirtualnych."""
    p = decode_progress(acc)
    if not p:
        return None
    raw = base64.b64decode(acc["data"][0])
    vt, vs = int.from_bytes(raw[8:16], "little"), int.from_bytes(raw[16:24], "little")
    p["mcap_sol"] = round(vs / 1e9 / (vt / 1e6) * 1e9, 3) if vt else None
    return p


def decode_progress(acc):
    """Konto krzywej pump.fun -> postep (z real_token_reserves @24) i complete @48."""
    try:
        raw = base64.b64decode(acc["data"][0])
    except (TypeError, KeyError, IndexError, ValueError):
        return None
    if len(raw) < 49:
        return None
    rt = int.from_bytes(raw[24:32], "little")
    return {"progress": max(0.0, min(1.0, 1 - rt / INIT_REAL_TOKENS_RAW)), "complete": bool(raw[48])}


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="ml_data")
    ap.add_argument("--summary-dir", default=None)
    ap.add_argument("--feed", default="http://chainfeed:8096", help="usluga chainfeed (GET /new_tokens)")
    ap.add_argument("--forensics", default=None, help="forensics_summary.json - glowne zrodlo startow (z lancucha)")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--flush-s", type=float, default=600.0)
    ap.add_argument("--img-rps", type=float, default=1.0, help="miniatury images.pump.fun na s (0 = bez obrazkow)")
    ap.add_argument("--img-delay-s", type=float, default=20.0, help="pierwsza proba pobrania obrazka po tylu s od startu")
    ap.add_argument("--img-max-age-s", type=float, default=1800.0)
    ap.add_argument("--img-dist", type=int, default=6, help="maks. odleglosc Hamminga dHash dla 'tego samego' obrazka")
    ap.add_argument("--img-keep-h", type=float, default=6.0)
    ap.add_argument("--hot-min", type=int, default=3, help="goraca grupa: tyle kopii w 30 min")
    ap.add_argument("--hot-max", type=int, default=50)
    ap.add_argument("--max-curves", type=int, default=300)
    ap.add_argument("--curve-every", type=float, default=60.0)
    ap.add_argument("--outcome-every", type=float, default=60.0, help="co ile s sprawdzac, ktore krzywe odczytac")
    ap.add_argument("--outcome-sample-s", type=float, default=300.0, help="odczyt zywych monet co tyle s (pierwsza godzina)")
    ap.add_argument("--outcome-alive", type=float, default=0.1, help="po 1 h probkujemy dalej tylko monety z postepem >= tyle")
    ap.add_argument("--dex-every", type=float, default=60.0, help="co ile s 5 list DexScreener (limit 60 zapytan/min)")
    ap.add_argument("--keep-days", type=int, default=60)
    return ap


def main():
    a = parser().parse_args()
    print(f"meme_collector: start, zapis do {a.out}, starty z {a.forensics or '-'} + {a.feed}, RPC {'tak' if os.environ.get('SOLANA_RPC') else 'brak'}", flush=True)
    Meme(a.out, a.summary_dir, a).run()


if __name__ == "__main__":
    main()
