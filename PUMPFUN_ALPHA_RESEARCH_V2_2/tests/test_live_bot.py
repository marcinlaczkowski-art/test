"""Bot livepart: wykonanie decyzji gradpart p1 (na sucho / na zywo), zabezpieczenia, podpis i dekodowanie transakcji."""
import base64
import time
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from nacl.signing import SigningKey  # noqa: E402

from tests.test_grad_bot import SOL, Alerts, Market  # noqa: E402
from tools.live_bot import LiveBot, parser  # noqa: E402
from tools.live_exec import WSOL, Executor, close_account_tx, read_compact_u16, sign_tx, tx_fee_payer  # noqa: E402
from tools.price_stream import b58encode  # noqa: E402

OWNER = b58encode(bytes([7]) * 32)
ACC = b58encode(bytes([8]) * 32)
PROG = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
BH = b58encode(bytes([9]) * 32)


class FakeEx:
    def __init__(self, live=False):
        self.live, self.pubkey, self.why_dry = live, OWNER if live else None, None if live else "test"
        self.calls, self.fail_next, self.sol_per_token, self.gap = [], 0, 1.0, 1.0
        self.unknown_next, self.st, self.balance_tokens = 0, {}, None

    def status(self, sig, history=True):
        return self.st.get(sig)

    def deltas(self, sig, i, o):
        return {"sol_spent": 60_000_000, "out_amount": 40_000_000_000} if i == WSOL else {"sol_received": 7, "out_amount": 7, "tokens_sold": 1}

    def sol_usd(self):
        return 100.0

    def decimals(self, mint):
        return 6

    def exec_price(self, mint, amount, dec, ttl):
        return self.px.get(mint) if hasattr(self, "px") else None

    def sol_balance(self):
        return 10 ** 9

    def token_balance(self, mint):
        return self.balance_tokens

    def close_empty(self, mint):
        return 2_000_000 if self.live else 0

    def swap(self, i, o, amount, max_impact=None, check=None):
        self.calls.append((i, o, amount))
        if check and i == WSOL:
            err = check({"outAmount": str(int(amount * 1000 * self.gap))})
            if err:
                return {"ok": False, "error": err}
        if self.fail_next:
            self.fail_next -= 1
            return {"ok": False, "error": "test"}
        if self.unknown_next:
            self.unknown_next -= 1
            return {"ok": False, "unknown": True, "sig": f"S{len(self.calls)}", "quote_out": amount * 1000 if i == WSOL else amount // 1000,
                    "error": "brak potwierdzenia"}
        if i == WSOL:
            return {"ok": True, "out_amount": amount * 1000, "sol_spent": amount, "impact": 0.01, "route": "Pump.fun Amm"}
        return {"ok": True, "out_amount": int(amount * self.sol_per_token / 1000), "tokens_sold": amount}


def bot(tmp_path, ex, *extra):
    m = Market("/coins/boards/graduated")
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--sim-latency-s", "0", "--quote-prices", "0", *extra])
    b = LiveBot(tmp_path, a, get=m.get, alerts=Alerts(), executor=ex)
    b.a.api_price_every = 0
    m.board = [("NEW", SOL, 3.0, "POOL1", 300)]
    m.price["NEW"] = 1.0
    return b, m


def test_dry_run_follows_p1_decisions_and_computes_result(tmp_path):
    ex = FakeEx()
    b, m = bot(tmp_path, ex)
    b.step()
    st = b.strats[0].st
    assert [p["mint"] for p in st["open"]] == ["NEW"] and b.a.stake == 5.0 and b.strats[0].key == "p1"
    lv = st["open"][0]["live"]
    assert lv["mode"] == "NA SUCHO" and lv["sol_in"] == 50_000_000 and lv["tokens"] == 50_000_000_000
    assert abs(lv["fill_entry"] - 0.0001) < 1e-12  # 0.05 SOL * $100 / 50 000 tokenow
    m.board = []
    m.price["NEW"] = 1.6  # +50% po kosztach -> sprzedaz 1/3
    b.step()
    assert ex.calls[-1][:2] == ("NEW", WSOL) and abs(ex.calls[-1][2] - 50_000_000_000 / 3) < 100 and st["open"][0]["live"]["tokens_left"] > 0
    m.price["NEW"] = 2.7  # +100% i +150% -> reszta
    b.step()
    assert not st["open"] and st["closed"][0]["live"]["tokens_left"] == 0
    c = st["closed"][0]["live"]
    assert abs(c["sol_out"] - 50_000_000) <= 2 and abs(c["pnl_usd"]) < 1e-3 and len(c["fills"]) >= 3
    s = json.loads((tmp_path / "livepart_summary.json").read_text(encoding="utf-8"))
    assert s["mode"] == "NA SUCHO" and s["live"]["closed"] == 1 and s["live"]["why_dry"] == "test"


def test_guards_block_new_buys_only(tmp_path):
    ex = FakeEx()
    b, m = bot(tmp_path, ex)
    (tmp_path / "livepart_STOP").write_text("")
    b.step()
    assert not b.strats[0].st["open"] and b.lv["blocked"] == 1 and not ex.calls
    (tmp_path / "livepart_STOP").unlink()
    ex.fail_next = 1  # nieudane kupno - pozycji nie ma
    b.step()
    assert not b.strats[0].st["open"] and b.lv["failed"][0]["side"] == "kupno"
    b.step()
    assert len(b.strats[0].st["open"]) == 1


def test_buy_skipped_when_quote_far_above_bot_price(tmp_path):
    ex = FakeEx()
    b, m = bot(tmp_path, ex)
    m.price["NEW"] = 0.00008  # cena bota; wycena daje 0.0001 (+25%)
    b.step()
    assert not b.strats[0].st["open"] and "wobec ceny bota" in b.lv["failed"][0]["error"]
    m.price["NEW"] = 0.000095  # +5% - kupuje
    b.step()
    assert len(b.strats[0].st["open"]) == 1


def test_daily_loss_limit(tmp_path):
    ex = FakeEx()
    b, m = bot(tmp_path, ex, "--daily-loss-usd", "1")
    b.step()
    ex.sol_per_token = 0.5  # sprzedaz po polowie ceny
    b.strats[0].close(b.strats[0].st["open"][0], 0.5, "test")
    assert b.strats[0].st["closed"][0]["live"]["pnl_usd"] == -2.5
    assert b.buy_block().startswith("dzienny limit")


def test_failed_sell_is_retried(tmp_path):
    ex = FakeEx()
    b, m = bot(tmp_path, ex, "--retry-every-s", "0")
    b.step()
    ex.fail_next = 1
    b.strats[0].close(b.strats[0].st["open"][0], 1.0, "test")
    assert len(b.lv["retry"]) == 1 and b.strats[0].st["closed"][0]["live"]["tokens_left"] > 0
    m.board = []
    b.step()
    assert not b.lv["retry"] and b.strats[0].st["closed"][0]["live"]["tokens_left"] == 0


def test_live_requires_flag_env_and_key(tmp_path):
    k = SigningKey.generate()
    f = tmp_path / "k.json"
    f.write_text(json.dumps(list(bytes(k) + bytes(k.verify_key))))
    a = parser().parse_args(["--dir", str(tmp_path), "--keypair", str(f)])
    assert not Executor.from_args(a, {"LIVE_TRADING": "YES"}).live  # bez --live
    a.live = True
    assert not Executor.from_args(a, {}).live  # bez LIVE_TRADING=YES
    ex = Executor.from_args(a, {"LIVE_TRADING": "YES"})
    assert ex.live and ex.pubkey == b58encode(bytes(k.verify_key))
    a.keypair = str(tmp_path / "brak.json")
    assert not Executor.from_args(a, {"LIVE_TRADING": "YES"}).live


def test_close_account_tx_sign_and_payer():
    k = SigningKey.generate()
    owner = b58encode(bytes(k.verify_key))
    raw = close_account_tx(owner, ACC, PROG, BH)
    assert tx_fee_payer(raw) == owner
    signed = sign_tx(raw, k)
    n, i = read_compact_u16(signed, 0)
    assert n == 1
    k.verify_key.verify(signed[i + 64:], signed[i:i + 64])  # rzuca wyjatek, gdy podpis zly


def _http(owner, payer, mint="TOK"):
    def http(url, body=None):
        if "/quote" in url:
            amt = int(url.split("amount=")[1].split("&")[0])
            i, o = url.split("inputMint=")[1].split("&")[0], url.split("outputMint=")[1].split("&")[0]
            return {"inputMint": i, "outputMint": o, "inAmount": str(amt), "outAmount": str(amt * 1000), "priceImpactPct": "0.02",
                    "routePlan": [{"swapInfo": {"label": "Pump.fun Amm"}}]}
        if "/swap" in url:
            return {"swapTransaction": base64.b64encode(close_account_tx(payer, ACC, PROG, BH)).decode()}
        m = body["method"]
        if m == "sendTransaction":
            return {"result": "SIG"}
        if m == "getSignatureStatuses":
            return {"result": {"value": [{"confirmationStatus": "confirmed", "err": None}]}}
        if m == "getTransaction":
            return {"result": {"transaction": {"message": {"accountKeys": [{"pubkey": owner}]}},
                               "meta": {"fee": 5000, "preBalances": [10 ** 9], "postBalances": [10 ** 9 - 52_000_000],
                                        "preTokenBalances": [], "postTokenBalances": [{"owner": owner, "mint": mint, "uiTokenAmount": {"amount": "777"}}]}}}
        return {}
    return http


def test_executor_dry_and_live_swap():
    a = SimpleNamespace(jup_url="J", rpc_url="R", slippage_bps=1000, max_priority_lamports=1, confirm_timeout_s=5)
    dry = Executor(a, http=_http(OWNER, OWNER))
    r = dry.swap(WSOL, "TOK", 100)
    assert r["ok"] and r["dry"] and r["out_amount"] == 100_000 and r["route"] == "Pump.fun Amm"
    k = SigningKey.generate()
    me = b58encode(bytes(k.verify_key))
    live = Executor(a, http=_http(me, me), signing_key=k, pubkey=me)
    r = live.swap(WSOL, "TOK", 100)
    assert r["ok"] and r["sig"] == "SIG" and r["sol_spent"] == 52_000_000 and r["out_amount"] == 777
    other = Executor(a, http=_http(me, OWNER), signing_key=k, pubkey=me)  # Jupiter zwraca transakcje z innym placacym
    r = other.swap(WSOL, "TOK", 100)
    assert not r["ok"] and "placacego" in r["error"]


@pytest.mark.parametrize("bad", [{"inputMint": WSOL, "outputMint": "X", "inAmount": "99", "outAmount": "1"}, {"error": "no route"}])
def test_quote_rejects_mismatch(bad):
    a = SimpleNamespace(jup_url="J", slippage_bps=1000)
    assert Executor(a, http=lambda u, b=None: bad).quote(WSOL, "X", 100) is None


# --- wybor strategii na stronie (LiveRunner) i usluga ustawien ---
from tools import live_profiles as LP  # noqa: E402
from tools.live_bot import LiveRunner  # noqa: E402
from tools.live_config_server import ConfigApp  # noqa: E402

DEF = {**LP.DEFAULT, "profiles": ["gradpart2:p1"], "pump_only": False}  # monety testowe nie maja adresow ...pump; strategie swieze PumpSwap


def runner(tmp_path, ex=None, board=(("NEW", SOL, 1.5, "POOL1", 300),)):
    m = Market("/coins/boards/graduated")
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--api-price-every", "0", "--sim-latency-s", "0", "--quote-prices", "0"])
    LP.save(tmp_path, DEF, 20)
    r = LiveRunner(tmp_path, a, get=m.get, alerts=Alerts(), executor=ex or FakeEx())
    m.board = list(board)
    for b in board:
        m.price[b[0]] = 1.0
    return r, m


def opened(r):
    return {pid: [p["mint"] for p in b.strats[0].st["open"]] for pid, b in r.bots.items() if b.strats[0].st["open"]}


def test_runner_default_strategy_and_all(tmp_path):
    r, m = runner(tmp_path, board=(("NEW", SOL, 1.5, "POOL1", 300), ("LATE", SOL, 4.0, "POOL2", 300)))
    r.step()
    assert opened(r) == {"gradpart2:p1": ["NEW"]}  # domyslnie ostry filtr: LATE (4 min po migracji) odpada
    s = json.loads((tmp_path / "livepart_summary.json").read_text(encoding="utf-8"))
    assert s["config"]["profiles"] == ["gradpart2:p1"] and len(s["profiles"]) == len(LP.PROFILES) and s["strategies"][0]["active"]
    LP.save(tmp_path, {**DEF, "profiles": ["all"], "max_open": 5}, 20)
    r.step()
    assert r.open_count() == 5 and len(r.bots) == len(LP.PROFILES) - len(LP.V3_PROFILES)  # wszystkie (bez Bota V3), limit otwartych lacznie
    assert LP.DEFAULT["profiles"] == ["v3:BM30"] and "v3:BM30" not in LP.active_ids({"profiles": ["all"]})


def test_runner_stop_keeps_selling_and_switch_keeps_open(tmp_path):
    r, m = runner(tmp_path)
    r.step()
    LP.save(tmp_path, {**DEF, "profiles": ["gradbot:v0"], "running": False}, 20)
    m.board.append(("NEW2", SOL, 1.0, "POOL3", 300))
    m.price["NEW2"] = 1.0
    r.step()
    assert opened(r) == {"gradpart2:p1": ["NEW"]}  # STOP: brak nowych kupn; stara strategia dalej trzyma pozycje
    m.price["NEW"] = 3.0  # +150% -> strategia wylaczona sprzedaje mimo STOP
    r.step()
    assert not opened(r) and r.bots["gradpart2:p1"].strats[0].st["closed"][0]["live"]["tokens_left"] == 0
    LP.save(tmp_path, {**DEF, "profiles": ["gradbot:v0"], "running": True}, 20)
    r.step()
    assert "gradbot:v0" in opened(r)


def test_runner_page_limits_and_stake(tmp_path):
    ex = FakeEx()
    r, m = runner(tmp_path, ex)
    LP.save(tmp_path, {**DEF, "stake": 10, "max_buys_day": 1}, 20)
    r.step()
    assert ex.calls[0][2] == 100_000_000  # $10 / $100 za SOL
    m.board.append(("NEW2", SOL, 1.0, "POOL3", 300))
    m.price["NEW2"] = 1.0
    r.step()
    assert r.open_count() == 1 and r.buy_block(r.bots["gradpart2:p1"]).startswith("limit 1 kupn")


def test_runner_migrates_old_state(tmp_path):
    (tmp_path / "livepart_state.json").write_text(json.dumps({"strategies": {"p1": {"open": [], "closed": []}}}))
    r, m = runner(tmp_path)
    assert (tmp_path / "livepart-gradpart-p1_state.json").exists() and "gradpart:p1" in r.bots


def test_config_app_password_lockout_and_merge(tmp_path):
    now = [1000.0]
    app = ConfigApp(tmp_path, "sekretne-haslo", 20, clock=lambda: now[0])
    assert ConfigApp(tmp_path, "krotkie", 20).update({"password": "krotkie"})[0] == 403
    assert app.update({"password": "sekretne-haslo", "stake": 50})[0] == 400
    code, j = app.update({"password": "sekretne-haslo", "profiles": ["all"], "max_open": 6})
    assert code == 200 and j["config"]["profiles"] == ["all"] and j["config"]["stake"] == 5.0
    code, j = app.update({"password": "sekretne-haslo", "running": False})
    assert j["config"]["max_open"] == 6 and j["config"]["running"] is False  # pozostale pola bez zmian
    for _ in range(5):
        assert app.update({"password": "zle"})[0] == 401
    assert app.update({"password": "sekretne-haslo", "running": True})[0] == 429
    now[0] += 601
    assert app.update({"password": "sekretne-haslo", "running": True})[0] == 200
    assert app.update({"password": "sekretne-haslo", "profiles": ["nie:ma"]})[0] == 400
    assert app.update({"password": "sekretne-haslo", "running": "false"})[0] == 400
    assert app.info()["config"]["running"] is True and "password" not in json.dumps(app.info())


# --- transakcje bez potwierdzenia, limity tylko z biezacego trybu ---
def test_unconfirmed_buy_kept_then_confirmed(tmp_path):
    ex = FakeEx(live=True)
    b, m = bot(tmp_path, ex)
    ex.unknown_next = 1
    b.step()
    p = b.strats[0].st["open"][0]
    assert p["live"]["unconfirmed"] == "S1" and b.lv["pending"]
    ex.st["S1"] = "ok"
    b.step()
    assert not b.lv["pending"] and p["live"]["tokens"] == 40_000_000_000 and p["live"]["sol_in"] == 60_000_000 and "unconfirmed" not in p["live"]


def test_unconfirmed_buy_rejected_or_decided_by_balance(tmp_path):
    ex = FakeEx(live=True)
    b, m = bot(tmp_path, ex, "--pending-max-s", "0")
    ex.unknown_next = 1
    b.step()
    ex.st["S1"] = "failed"
    m.board = []
    b.step()
    assert not b.strats[0].st["open"]  # kupno nie weszlo - pozycja usunieta
    m.board = [("NEW", SOL, 3.0, "POOL1", 300)]
    ex.unknown_next, ex.balance_tokens = 1, 123
    b.step()
    m.board = []
    b.step()  # brak odpowiedzi wezla, ale tokeny sa w portfelu - pozycja zostaje z faktyczna iloscia
    assert b.strats[0].st["open"][0]["live"]["tokens_left"] == 123


def test_unconfirmed_sell_not_sent_twice(tmp_path):
    ex = FakeEx(live=True)
    b, m = bot(tmp_path, ex, "--retry-every-s", "0")
    b.step()
    ex.unknown_next = 1
    b.strats[0].close(b.strats[0].st["open"][0], 1.0, "test")
    assert b.lv["retry"][0]["sig"]
    n = len(ex.calls)
    m.board = []
    b.step()  # status nieznany - czekamy, nie wysylamy drugi raz
    assert len(ex.calls) == n and b.lv["retry"]
    ex.st[b.lv["retry"][0]["sig"]] = "ok"
    b.step()
    assert len(ex.calls) == n and not b.lv["retry"] and b.strats[0].st["closed"][0]["live"]["tokens_left"] == 0


def test_dry_positions_do_not_count_in_live_limits(tmp_path):
    r, m = runner(tmp_path, ex=FakeEx(live=True))
    b = r.bot("gradbot:v0")
    b.strats[0].st["open"].append({"mint": "X", "live": {"mode": "NA SUCHO"}})
    r.st["buys"] = [1e12, [1e12, "NA SUCHO"]]
    assert r.open_count() == 0 and r.buys_since(0) == 0


def test_executor_unknown_after_short_timeout():
    k = SigningKey.generate()
    me = b58encode(bytes(k.verify_key))
    base = _http(me, me)

    def http(url, body=None):
        if body and body.get("method") == "getSignatureStatuses":
            return {"result": {"value": [None]}}
        return base(url, body)
    a = SimpleNamespace(jup_url="J", rpc_url="R", slippage_bps=1000, max_priority_lamports=1, confirm_timeout_s=0.5)
    r = Executor(a, http=http, signing_key=k, pubkey=me).swap(WSOL, "TOK", 100)
    assert not r["ok"] and r["unknown"] and r["sig"] == "SIG" and r["quote_out"] == 100_000


# --- symulacja realna: opoznienie, wyceny Jupitera, oplaty, tylko pump.fun ---
class SimEx(FakeEx):
    """Na sucho z wycena zalezna od ceny rynkowej (m.price) - jak Jupiter."""

    def __init__(self, market):
        super().__init__()
        self.m, self.px = market, {}

    def swap(self, i, o, amount, max_impact=None, check=None):
        self.calls.append((i, o, amount))
        mint = o if i == WSOL else i
        p = self.m.price[mint]
        if i == WSOL:
            out = int(amount / 1e9 * 100 / p * 1e6)
            if check:
                err = check({"outAmount": str(out)})
                if err:
                    return {"ok": False, "error": err}
            return {"ok": True, "dry": True, "out_amount": out, "in_amount": amount}
        return {"ok": True, "dry": True, "out_amount": int(amount / 1e6 * p / 100 * 1e9), "tokens_sold": amount}


def test_sim_latency_fills_at_later_price_and_charges_fees(tmp_path):
    m = Market("/coins/boards/graduated")
    ex = SimEx(m)
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--sim-latency-s", "0.2", "--api-price-every", "0"])
    b = LiveBot(tmp_path, a, get=m.get, alerts=Alerts(), executor=ex)
    m.board, m.price["NEW"] = [("NEW", SOL, 3.0, "POOL1", 300)], 1.0
    b.step()
    p = b.strats[0].st["open"][0]
    assert p["live"]["pending_buy"] and not ex.calls  # zlecenie czeka na wykonanie
    m.price["NEW"] = 1.05  # cena w chwili wykonania wyzsza
    time.sleep(0.25)
    m.board = []
    b.step()
    lv = p["live"]
    assert "pending_buy" not in lv and lv["sol_in"] == 50_000_000 + 110_000  # $5 + oplata sieci i napiwek Jito
    assert abs(p["entry"] - lv["fill_entry"]) < 1e-12 and p["signal_entry"] == 1.0 and lv["fill_entry"] > 1.05
    ex.px["NEW"] = lv["fill_entry"] * 1.6  # realna wycena sprzedazy +60% -> sprzedaz 1/3 (po opoznieniu)
    m.price["NEW"] = 1.7
    b.step()
    assert lv["sim_sells"] and lv["tokens_left"] == lv["tokens"]
    time.sleep(0.25)
    b.step()
    assert lv["tokens_left"] < lv["tokens"] and lv["fills"][-1]["side"] == "sprzedaż"


def test_quote_price_reveals_dead_pool(tmp_path):
    m = Market("/coins/boards/graduated")
    ex = SimEx(m)
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--sim-latency-s", "0", "--api-price-every", "0", "--max-hold-h", "0.0006"])
    b = LiveBot(tmp_path, a, get=m.get, alerts=Alerts(), executor=ex)
    m.board, m.price["NEW"] = [("NEW", SOL, 3.0, "POOL1", 300)], 1.0
    b.step()
    ex.px["NEW"] = 1e-15  # pula oprozniona: pump.fun dalej pokazuje 1.0, wycena sprzedazy ~0
    m.board = []
    b.step()
    assert b.strats[0].st["open"][0]["unreal"] < -0.99  # od razu widac realna wartosc
    time.sleep(2.2)
    b.step()
    c = b.strats[0].st["closed"][0]
    assert c["result"] < -0.99  # wynik papierowy z realnej wyceny, nie 'zamrozonej' ceny


def test_pump_only_filter(tmp_path):
    m = Market("/coins/boards/graduated")
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--sim-latency-s", "0", "--quote-prices", "0", "--pump-only"])
    b = LiveBot(tmp_path, a, get=m.get, alerts=Alerts(), executor=FakeEx())
    m.board = [("AAApump", SOL, 3.0, "POOL1", 300), ("METEORA", SOL, 3.0, "POOL2", 300)]
    m.price.update(AAApump=1.0, METEORA=1.0)
    b.step()
    assert [p["mint"] for p in b.strats[0].st["open"]] == ["AAApump"]
    assert any("nie pump.fun" in w for x in b.watch if x["mint"] == "METEORA" for w in x["why_not"])


def test_realpaper_static_runner(tmp_path):
    m = Market("/coins/boards/graduated")
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--api-price-every", "0", "--sim-latency-s", "0", "--quote-prices", "0",
                             "--runner-name", "realpaper", "--static-profiles", "all"])
    r = LiveRunner(tmp_path, a, get=m.get, alerts=Alerts(), executor=FakeEx())
    m.board, m.price["NEW"] = [("NEW", SOL, 1.5, "POOL1", 300)], 1.0
    r.step()
    s = json.loads((tmp_path / "realpaper_summary.json").read_text(encoding="utf-8"))
    assert s["bot"] == "realpaper" and len(r.active) == len(LP.PROFILES) - len(LP.V3_PROFILES) and r.open_count() >= 6 and s["sim"]["static"]
    assert (tmp_path / "realpaper-gradbot-v0_state.json").exists() and not (tmp_path / "livepart_summary.json").exists()


def test_burn_close_tx_layout():
    from tools.live_cleanup import burn_close_tx
    k = SigningKey.generate()
    owner = b58encode(bytes(k.verify_key))
    raw = burn_close_tx(owner, ACC, b58encode(bytes([5]) * 32), PROG, 123, BH)
    assert tx_fee_payer(raw) == owner
    signed = sign_tx(raw, k)
    n, i = read_compact_u16(signed, 0)
    k.verify_key.verify(signed[i + 64:], signed[i:i + 64])
    msg = signed[i + 64:]
    assert msg[:3] == bytes([1, 0, 1]) and msg[-1] == 9 and int.from_bytes(msg[-15:-7], "little") == 123


def test_pump_coin_uses_stream_with_quote_correction(tmp_path):
    class Ex(FakeEx):
        def __init__(self):
            super().__init__()
            self.px_cache, self.q = {}, 0

        def exec_price(self, mint, amount, dec, ttl):
            hit = self.px_cache.get(mint)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            self.q += 1
            self.px_cache[mint] = (time.time(), 0.98)  # realna sprzedaz 2% ponizej ceny strumienia
            return 0.98
    ex = Ex()
    m = Market("/coins/boards/graduated")
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--sim-latency-s", "0", "--api-price-every", "0"])
    b = LiveBot(tmp_path, a, get=m.get, alerts=Alerts(), executor=ex)
    mint = "AAApump"
    lv = {"tokens_left": 10, "dec": 6}
    b.stream = {mint: {"usd": 1.0, "ts": time.time()}}
    px, _ = b.held_price(mint, lv)
    assert abs(px - 0.98) < 1e-12 and ex.q == 1
    b.stream = {mint: {"usd": 1.5, "ts": time.time()}}  # strumien sie rusza - cena co ~1 s bez nowej wyceny
    px, _ = b.held_price(mint, lv)
    assert abs(px - 1.47) < 1e-12 and ex.q == 1
    ex.px = {}
    px, _ = b.held_price("METEORA", {"tokens_left": 10, "dec": 6})  # inne monety - wycena Jupitera
    assert px == 0.98 and ex.q == 2


# --- Meteora DAMM v2: cena i plynnosc ze strumienia ---
def test_liquidity_rules_for_non_pump_coins(tmp_path):
    m = Market("/coins/boards/graduated")
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--sim-latency-s", "0", "--quote-prices", "0", "--api-price-every", "0"])
    b = LiveBot(tmp_path, a, get=m.get, alerts=Alerts(), executor=FakeEx())
    m.board, m.price["MET"] = [("MET", SOL, 3.0, "POOL1", 300)], 1.0
    sp = {"updated_at_ms": time.time() * 1000, "connected": True, "prices": {"MET": {"usd": 1.0, "ts": time.time(), "liq_sol": 4.0, "src": "damm"}}}
    (tmp_path / "stream_prices.json").write_text(json.dumps(sp))
    b.step()
    assert not b.strats[0].st["open"]  # 4 SOL w puli < 10
    sp["prices"]["MET"]["liq_sol"] = 30.0
    sp["updated_at_ms"] = time.time() * 1000
    (tmp_path / "stream_prices.json").write_text(json.dumps(sp))
    b.blocked_seen.clear()
    b.step()
    assert len(b.strats[0].st["open"]) == 1
    sp["prices"]["MET"].update(liq_sol=12.0, ts=time.time())  # odplyw 60% SOL z puli -> sprzedaz calosci
    sp["updated_at_ms"] = time.time() * 1000
    (tmp_path / "stream_prices.json").write_text(json.dumps(sp))
    m.board = []
    b.step()
    c = b.strats[0].st["closed"][0]
    assert c["reason"].startswith("odpływ płynności") and c["live"]["tokens_left"] == 0
    assert c["exit"] <= c["entry"] * 0.41  # cena papierowa w proporcji SOL w puli (30 -> 12), nie ostatnia transakcja


def test_jito_tip_in_swap_and_parallel_send():
    k = SigningKey.generate()
    me = b58encode(bytes(k.verify_key))
    base, sent = _http(me, me), []

    def http(url, body=None, timeout=None):
        if url == "JITO":
            sent.append(body["method"])
            return {"result": "SIG"}
        if "/swap" in url and "/quote" not in url:
            sent.append(body["prioritizationFeeLamports"])
        return base(url, body)
    a = SimpleNamespace(jup_url="J", rpc_url="R", slippage_bps=1000, max_priority_lamports=1, confirm_timeout_s=5,
                        jito_tip_lamports=100000, jito_url="JITO")
    ex = Executor(a, http=http, signing_key=k, pubkey=me)
    ex.http_json = http
    r = ex.swap(WSOL, "TOK", 100)
    assert r["ok"] and sent[0] == {"jitoTipLamports": 100000} and "sendTransaction" in sent


def test_realpaper_reset_archives_and_starts_clean(tmp_path):
    m = Market("/coins/boards/graduated")
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--api-price-every", "0", "--sim-latency-s", "0",
                             "--quote-prices", "0", "--runner-name", "realpaper", "--static-profiles", "all"])
    r = LiveRunner(tmp_path, a, get=m.get, alerts=Alerts(), executor=FakeEx())
    m.board, m.price["NEW"] = [("NEW", SOL, 1.5, "POOL1", 300)], 1.0
    r.step()
    assert r.open_count() > 0
    app = ConfigApp(tmp_path, "sekretne-haslo", 20)
    assert app.reset({"password": "zle"})[0] == 401 and not (tmp_path / "realpaper_RESET").exists()
    assert app.reset({"password": "sekretne-haslo"})[0] == 200
    m.board = []
    r.step()
    s = json.loads((tmp_path / "realpaper_summary.json").read_text(encoding="utf-8"))
    assert r.open_count() == 0 and all(not x["open"] and not x["closed"] for x in s["strategies"])
    arch = list((tmp_path / "archive").iterdir())
    assert len(arch) == 1 and (arch[0] / "realpaper_runner.json").exists()


def test_reset_ignored_for_live_bot(tmp_path):
    r, m = runner(tmp_path)
    r.step()
    (tmp_path / "livepart_RESET").write_text("1")
    r.step()
    assert r.open_count() == 1 and not (tmp_path / "archive").exists()


def test_reset_endpoint_for_both_simulations(tmp_path):
    app = ConfigApp(tmp_path, "sekretne-haslo", 20)
    assert app.reset({"password": "sekretne-haslo"}, "realpaper2")[0] == 200 and (tmp_path / "realpaper2_RESET").exists()
    assert app.reset({"password": "sekretne-haslo"}, "livepart")[0] == 404 and not (tmp_path / "livepart_RESET").exists()


def test_summary_has_equity_with_open_positions(tmp_path):
    r, m = runner(tmp_path)
    r.step()
    m.price["NEW"] = 2.0  # otwarta pozycja wyceniona wyzej
    m.board = []
    r.step()
    s = json.loads((tmp_path / "livepart_summary.json").read_text(encoding="utf-8"))
    ls = s["strategies"][0]["live_stats"]
    assert ls["open"] == 1 and ls["open_pnl_usd"] > 0 and ls["equity_usd"] == round(ls["pnl_usd"] + ls["open_pnl_usd"], 2)
    assert s["live"]["equity_usd"] == ls["equity_usd"]


def test_auto_pick_rules():
    now = 1e9
    rows = {"a:p1": [(now - 60, 0.5, "pump")] * 40, "b:v0": [(now - 60, 0.1, "pump"), (now - 60, -0.05, "pump")] * 20,
            "c:v0": [(now - 60, 1.0, "pump")] * 10, "d:v0": [(now - 60, 2.0, "inne")] * 40}
    assert LP.auto_pick(rows, now, group="pump")[0] == "a:p1"
    assert LP.auto_pick(rows, now)[0] == "d:v0"  # bez filtra grupy
    assert LP.auto_pick({"a": [(now - 60, -0.1, "pump")] * 50}, now)[0] is None
    assert LP.auto_pick({"a": [(now - 8 * 3600, 1.0, "pump")] * 50}, now)[0] is None  # poza oknem 6 h


def test_runner_auto_uses_simulation(tmp_path):
    r, m = runner(tmp_path)
    sim = {"strategies": [{"key": "gradbot:v0", "closed": [{"mint": "Xpump", "exit_ts": time.time() - 60, "live": {"pnl_usd": 0.4, "group": "pump"}}] * 35}]}
    (tmp_path / "realpaper_summary.json").write_text(json.dumps(sim))
    LP.save(tmp_path, {**DEF, "profiles": ["auto"], "pump_only": True}, 20)
    r.step()
    assert not r.active and r.auto["top2"] == ["gradbot:v0"]  # histereza: pierwsza ocena - jeszcze nie gra
    r.auto["ts"] = 0
    r.step()
    assert r.active == {"gradbot:v0"} and r.auto["pick"] == "gradbot:v0"
    s = json.loads((tmp_path / "livepart_summary.json").read_text(encoding="utf-8"))
    assert s["entry_rule"].startswith("AUTO:")


def test_auto_choose_hysteresis():
    assert LP.auto_choose(["a", "b"], None, None) is None
    assert LP.auto_choose(["a", "b"], ["b", "c"], None) == "b"
    assert LP.auto_choose(["c", "a"], ["c", "x"], "a") == "a"  # poprzednia nadal z przewaga i w top-2 - zostaje
    assert LP.auto_choose(["c", "d"], ["c", "x"], "a") == "c"
    assert LP.auto_choose([], ["c"], "a") is None


def test_realpaper3_blacklist_rejects_flagged_creator(tmp_path):
    m = Market("/coins/boards/graduated")

    def get(url):
        j = m.get(url)
        if "/boards/graduated" in url:
            for c in j["coins"]:
                c["creator"] = "BADCRE" if c["mint"] == "NEW" else "OKCRE"
        return j
    (tmp_path / "wallet_memory.json").write_text(json.dumps({"bad": {}, "bad_creators": {"BADCRE": time.time()}, "good": {}, "bad_names": {}}))
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--api-price-every", "0", "--sim-latency-s", "0",
                             "--quote-prices", "0", "--runner-name", "realpaper3", "--static-profiles", "gradbot:v0", "--blacklist", "1"])
    r = LiveRunner(tmp_path, a, get=get, alerts=Alerts(), executor=FakeEx())
    m.board = [("NEW", SOL, 1.5, "POOL1", 300), ("GOOD", SOL, 1.5, "POOL2", 300)]
    m.price.update(NEW=1.0, GOOD=1.0)
    r.step()
    assert opened(r) == {"gradbot:v0": ["GOOD"]}


def test_dry_sell_quote_capped_by_recent_trades():
    from tools.live_exec import Executor, WSOL
    a = SimpleNamespace(jup_url="J", rpc_url="R", slippage_bps=1000, max_priority_lamports=1, confirm_timeout_s=5)
    trades = {"trades": [{"baseAmount": {"raw": "1000000", "decimals": 6}, "valueNative": "0.001"} for _ in range(5)]}  # 1e-9 SOL/jedn.

    def http(u, b=None):
        if "/trades/" in u:
            return trades
        if "amount=" not in u:
            return {}
        amt = int(u.split("amount=")[1].split("&")[0])
        return {"inputMint": "TOK", "outputMint": WSOL, "inAmount": str(amt), "outAmount": str(amt * 6), "priceImpactPct": "0.01"}
    ex = Executor(a, http=http)
    ex.sol_usd = lambda: 100.0
    q = ex.quote("TOK", WSOL, 10 ** 9)  # rynek: 1 SOL, wycena 6x wyzsza
    assert q["capped"] and int(q["outAmount"]) == 10 ** 9 and ex.capped == 1
    r = ex.swap("TOK", WSOL, 10 ** 9)
    assert r["ok"] and r["dry"] and r["out_amount"] == 10 ** 9
    assert abs(ex.exec_price("TOK", 10 ** 9, 6, 0) - 0.1) < 1e-9  # 1000 tokenow za 1 SOL ($100) -> $0.1 (nie $0.6)
    trades["trades"] = trades["trades"][:2]  # za malo transakcji - wycena bez zmian
    ex.mk_cache.clear()
    assert int(ex.quote("TOK", WSOL, 10 ** 9)["outAmount"]) == 6 * 10 ** 9


def test_void_position_removed_from_results(tmp_path, monkeypatch):
    import tools.live_bot as LB
    b, m = bot(tmp_path, FakeEx())
    st = json.loads(json.dumps(b.st))
    st["strategies"][b.strats[0].key]["closed"] = [{"mint": "FAKE", "entry_ts": 1, "live": {"pnl_usd": 31.5}},
                                                   {"mint": "OK", "entry_ts": 2, "live": {"pnl_usd": -1.0}}]
    b.state_path.write_text(json.dumps(st), encoding="utf-8")
    monkeypatch.setitem(LB.VOID_POS, (b.a.name, "FAKE", 1), "fikcyjna wycena")
    b2, _ = bot(tmp_path, FakeEx())
    st = b2.strats[0].st
    assert [p["mint"] for p in st["closed"]] == ["OK"] and st["void"][0]["pnl_usd"] == 31.5


def test_dump_exit_t2_on_all_strategies(tmp_path):
    import tools.live_bot as LB
    LB.DUMP_TRADES.clear()
    b, m = bot(tmp_path, FakeEx(), "--dump-exit-t2", "--dump-check-s", "0")
    b.step()
    s = b.strats[0]
    assert len(s.st["open"]) == 1
    p = s.st["open"][0]
    e = p["entry_ts"]
    trades = [{"blockTimeMs": (e - 60 + i) * 1000, "side": "buy", "trader": {"address": f"BIG{i}"}, "valueNative": str(2 + i)} for i in range(5)]
    base = m.get

    def get(u):
        return {"trades": list(reversed(trades))} if "/trades/" in u else base(u)
    b.get = get
    m.board = []
    b.step()  # brak sprzedazy - bez wyjscia, najwieksi kupujacy zapamietani
    assert s.st["open"] and set(s.st["open"][0]["early"]) == {f"BIG{i}" for i in range(5)}
    trades += [{"blockTimeMs": (e + 30 + i * 4) * 1000, "side": "sell", "trader": {"address": f"BIG{i}"}, "valueNative": "1"} for i in range(3)]
    b.step()
    assert not s.st["open"] and s.st["closed"][0]["reason"] == "zrzut: T2: 3 duzi wcześni kupujący sprzedają w 15 s"


def test_dump_exit_t2_off_by_default(tmp_path):
    b, m = bot(tmp_path, FakeEx())
    assert not b.a.dump_exit_t2



def test_dump_trades_shared_per_coin(tmp_path):
    import tools.live_bot as LB
    LB.DUMP_TRADES.clear()
    b, m = bot(tmp_path, FakeEx(), "--dump-exit-t2", "--dump-check-s", "60")
    b.step()
    calls = []
    base = m.get
    b.get = lambda u: (calls.append(u) or {"trades": []}) if "/trades/" in u else base(u)
    b.strats[0].st["open"][0]["dump_ts"] = 0
    b.dump_exits()
    b.strats[0].st["open"][0]["dump_ts"] = 0  # druga strategia / kolejne sprawdzenie w oknie - bez nowego zapytania
    b.dump_exits()
    assert len(calls) == 1 and b.a.dump_check_s == 60
    assert LB.parser().parse_args(["--dir", "."]).dump_check_s == 6.0



def test_force_pump_only_runner(tmp_path):
    from tools.live_bot import LiveRunner
    a = parser().parse_args(["--dir", str(tmp_path), "--runner-name", "realpump", "--static-profiles", "all", "--force-pump-only"])
    r = LiveRunner(tmp_path, a, get=Market("/coins/boards/graduated").get, executor=FakeEx())
    b = r.bot("gradbot:v0")
    assert b.a.pump_only
    r.reload()
    r.step()  # odczyt ustawien w cyklu nie moze zdjac wymuszenia
    assert r.bot("gradbot:v0").a.pump_only
    a2 = parser().parse_args(["--dir", str(tmp_path / "x"), "--runner-name", "realx", "--static-profiles", "all"])
    (tmp_path / "x").mkdir()
    assert not LiveRunner(tmp_path / "x", a2, get=Market("/x").get, executor=FakeEx()).bot("gradbot:v0").a.pump_only



def test_no_exit_decision_before_buy_fills(tmp_path):
    m = Market("/coins/boards/graduated")
    ex = SimEx(m)
    a = parser().parse_args(["--dir", str(tmp_path), "--board-every", "0", "--min-pool-sol", "0", "--sim-latency-s", "0.2", "--api-price-every", "0"])
    b = LiveBot(tmp_path, a, get=m.get, alerts=Alerts(), executor=ex)
    m.board, m.price["NEW"] = [("NEW", SOL, 3.0, "POOL1", 300)], 1.0
    lim = b.lim
    b.lim = lambda k: 1.0 if k == "max_entry_gap" else lim(k)  # bez limitu poslizgu - sprawdzamy sama kolejnosc decyzji
    b.step()
    s = b.strats[0]
    p = s.st["open"][0]
    m.board = []
    m.price["NEW"] = 1.12  # cel +10% osiagniety zanim kupno sie wykonalo - bez sprzedazy i bez anulowania kupna
    b.step()
    assert s.st["open"] == [p] and not s.st["closed"] and p["live"]["pending_buy"]
    time.sleep(0.25)
    b.step()
    lv = p["live"]
    assert "pending_buy" not in lv and not lv.get("cancelled") and lv["sol_in"] > 0 and not s.st["closed"]  # kupione po cenie z chwili wykonania



def test_force_grad_window(tmp_path):
    from tools.live_bot import LiveRunner
    a = parser().parse_args(["--dir", str(tmp_path), "--runner-name", "reallate", "--static-profiles", "all", "--force-grad-window", "10,30"])
    r = LiveRunner(tmp_path, a, get=Market("/coins/boards/graduated").get, executor=FakeEx())
    for pid in ("gradbot:v0", "gradpart2:p1"):  # takze profil z wlasnym limitem 2 min
        b = r.bot(pid)
        assert (b.a.min_grad_min, b.a.max_grad_min) == (10.0, 30.0)


def test_min_grad_min_skips_early_coins(tmp_path):
    b, m = bot(tmp_path, FakeEx(), "--min-grad-min", "10", "--max-grad-min", "30")
    m.board = [("NEW", SOL, 3.0, "POOL1", 300), ("LATE", SOL, 15.0, "POOL2", 300)]
    m.price["LATE"] = 1.0
    b.step()
    assert [p["mint"] for p in b.strats[0].st["open"]] == ["LATE"]


def test_force_max_hold_min(tmp_path):
    from tools.live_bot import LiveRunner
    a = parser().parse_args(["--dir", str(tmp_path), "--runner-name", "real2min", "--static-profiles", "all", "--force-max-hold-min", "2"])
    r = LiveRunner(tmp_path, a, get=Market("/coins/boards/graduated").get, executor=FakeEx())
    for pid in ("gradbot:v0", "gradpart:p1", "gradpartf20:p1"):  # 15 min, 1 h, 20 min -> wszystkie 2 min
        assert abs(r.bot(pid).a.max_hold_h - 2 / 60) < 1e-9
