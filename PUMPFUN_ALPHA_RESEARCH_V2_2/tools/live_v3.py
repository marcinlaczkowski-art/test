"""
Strategia Bota V3 (np. BM30) w bocie LIVE: te same decyzje co w symulacji Bot V3 (wejscie B +30 s, filtry portfeli, wyjscie
mikrostruktury, wyjscie alarmowe przed zrzutem), a wykonanie jak w bocie LIVE:
  * NA SUCHO: dokladnie symulacja Bota V3 (wycena Jupitera z opoznieniem),
  * NA ZYWO: prawdziwe transakcje Jupitera (te same zabezpieczenia co reszta bota LIVE: wybor strategii i START/STOP na stronie,
    stawka, dzienny limit straty, limit kupn i otwartych pozycji, rezerwa SOL; nieudana sprzedaz jest ponawiana, martwa moneta
    odpisywana, kupno bez potwierdzenia sprawdzane w tle).
Uzywane przez LiveRunner (tools/live_bot.py) dla profili z "engine": "v3" (tools/live_profiles.py).
"""
import time

from tools.hold_bot import log
from tools.live_exec import WSOL
from tools.v3_bot import STRATS, Memory, SEED, V3Bot, parser as v3_parser

LAMPORTS = 10 ** 9


class StratView:
    """Widok jednej strategii Bota V3 w formacie, ktorego uzywa LiveRunner (st = slownik z open/closed, summary())."""

    def __init__(self, bot, key):
        self.bot, self.key = bot, key

    @property
    def st(self):
        return self.bot.st["strategies"][self.key]

    def summary(self):
        now = self.bot.clock()
        row = next(s for s in self.bot.summary(now)["strategies"] if s["key"] == self.key)
        return {k: row[k] for k in ("key", "name", "rules", "stats", "open", "closed")}


class LiveV3Bot(V3Bot):
    def __init__(self, d, a, get=None, alerts=None, executor=None, runner=None, profile=None, key="BM30", clock=time.time):
        name = runner.bot_name(profile) if runner else f"livepart-v3-{key}"
        # parametry jak w symulacji Bot V3 (v3sim), bez wlasnych limitow V3 - limity kapitalu sa wspolne w LiveRunner
        va = v3_parser().parse_args(["--dir", str(d), "--name", name, "--pause-s", "0", "--daily-loss-frac", "0", "--max-open", "1000"])
        for k in ("slippage_bps", "rpc_url", "jup_url", "jup_price_url", "interval"):
            if hasattr(a, k):
                setattr(va, k, getattr(a, k))
        va.stake = a.stake
        va.live = executor.live if executor else False
        for k in ("retry_every_s", "dead_tries", "dead_impact", "max_sell_impact", "pending_max_s", "reserve_sol", "sim_fee_lamports"):
            setattr(va, k, getattr(a, k))
        va.pump_only = getattr(a, "pump_only", True)
        if va.live:
            va.latency_s = 0.0  # prawdziwe opoznienie = czas transakcji
        super().__init__(d, va, get=get, executor=executor, clock=clock)
        self.key, self.runner, self.profile, self.alerts = key, runner, profile, alerts
        self.st["strategies"] = {key: self.st["strategies"][key]}  # tylko wybrana strategia
        # wlasna pamiec portfeli (bez wyscigu zapisu z v3sim) + lista startowa; czarna lista v3sim dopisywana co godzine w step()
        self.mem = Memory(d / f"{name}_wallet_memory.json", SEED)
        self.mem_ro = False  # wlasny plik pamieci (zapis w save()); czarna liste v3sim dopisuje step()
        self.mode = "NA ŻYWO" if self.ex.live else "NA SUCHO"
        lv = self.st.setdefault("live", {})
        for k, v in (("failed", []), ("retry", []), ("blocked", 0), ("buys", []), ("pending", [])):
            lv.setdefault(k, v)
        self.lv = lv
        self.strats = [StratView(self, key)]
        self.balance = (0.0, None)
        self.blocked_seen = set()
        self.watch = []

    # --- zgodnosc z LiveRunner
    def sol_balance(self, fresh=False):
        ts, v = self.balance
        if fresh or v is None or time.time() - ts > 30:
            v = self.ex.sol_balance()
            self.balance = (time.time(), v)
        return v

    def note_blocked(self, mint, symbol, why):
        if mint in self.blocked_seen or why == "strategia nie jest wybrana":
            return
        self.blocked_seen.add(mint)
        self.lv["blocked"] += 1
        log(f"[live] {self.profile}: {symbol or mint[:8]}: nie kupuje - {why}")

    def fail(self, p, side, r):
        row = {"ts": int(time.time()), "mint": p["mint"], "symbol": p.get("symbol"), "side": side, "error": r.get("error"), "sig": r.get("sig")}
        self.lv["failed"] = ([row] + self.lv["failed"])[:50]
        if self.alerts:
            self.alerts.send("LIVE BLAD", f"{p.get('symbol') or p['mint'][:8]}: {side} nieudane ({r.get('error')})"
                             + (" - SPRAWDZ PORTFEL" if r.get("unknown") else ""), mint=p["mint"])

    def dips(self, now):  # strategie z ponownymi wejsciami na dolkach nie sa w bocie LIVE
        pass

    def maybe_reset(self, now):  # wyniki bota LIVE nie sa kasowane (reset tylko w symulacji - LiveRunner)
        pass

    def try_enter(self, key, c, now, extra=None):
        if key != self.key:
            return
        s = self.st["strategies"][key]
        block = self.runner.buy_block(self) if self.runner else None
        if not block and self.a.pump_only and c["grp"] != "pump":
            block = "tylko monety pump.fun (ustawienie na stronie)"
        if block:
            self.note_blocked(c["mint"], c["symbol"], block)
            return
        if any(p["mint"] == c["mint"] for p in s["open"]) or any(q["mint"] == c["mint"] and q["kind"] == "buy" for q in self.queue):
            return
        self.queue.append({"due": now + self.a.latency_s, "kind": "buy", "strat": s, "key": key, "mint": c["mint"], "stake": self.a.stake,
                           "decided": now, **(extra or {})})

    def record_buy(self):
        buys = self.runner.st if self.runner else self.lv
        from tools.live_bot import day_start
        buys["buys"] = [t for t in buys["buys"] if (t[0] if isinstance(t, list) else t) >= day_start(time.time()) - 86400] + [[time.time(), self.mode]]

    # --- wykonanie
    def do_buy(self, q, now):
        if not self.ex.live:
            n = len(self.st["strategies"][self.key]["open"])
            super().do_buy(q, now)  # symulacja jak Bot V3
            if len(self.st["strategies"][self.key]["open"]) > n:
                self.record_buy()
            return
        c, s = self.coins.get(q["mint"]), q["strat"]
        if not c:
            return
        su = self.sol_usd()
        lam = int(q["stake"] / su * LAMPORTS)
        max_imp = min(self.a.max_impact, self.runner.cfg["max_impact"]) if self.runner else self.a.max_impact

        def roundtrip(quote):  # jak w symulacji: natychmiastowa sprzedaz musi oddac >= --min-roundtrip wydanego SOL
            back = self.ex.quote(c["mint"], WSOL, int(quote["outAmount"]))
            if not back or int(back["outAmount"]) < lam * self.a.min_roundtrip:
                return "drogie wejście (opłaty/poślizg)"
            return None
        pos = {"mint": c["mint"], "symbol": c["symbol"]}
        r = self.ex.swap(WSOL, c["mint"], lam, max_impact=max_imp, check=roundtrip)
        if r.get("unknown") and r.get("sig"):  # wyslana bez potwierdzenia - zakladamy kupno wg wyceny, sprawdzamy w tle
            self.fail(pos, "kupno", r)
            r = {**r, "ok": True, "out_amount": r.get("quote_out"), "unconfirmed": True}
        if not r.get("ok") or not r.get("out_amount"):
            s["blocked"][r.get("error") or "kupno nieudane"] = s["blocked"].get(r.get("error") or "kupno nieudane", 0) + 1
            if r.get("sig"):
                self.fail(pos, "kupno", r)
            return
        dec = self.ex.decimals(c["mint"])
        spent, tokens = int(r.get("sol_spent", lam)), int(r["out_amount"])
        p = self.open_position(s, c, q, now, spent, tokens, dec, r.get("impact"), su, self.mode)
        p["live"]["fills"][0].update(route=r.get("route"), sig=r.get("sig"))
        if r.get("unconfirmed"):
            p["live"]["unconfirmed"] = r["sig"]
            self.lv["pending"].append({"key": f"{p['mint']}:{p['entry_ts']}", "sig": r["sig"], "side": "kupno", "ts": time.time()})
        self.record_buy()
        self.balance = (0.0, None)
        if self.alerts:
            self.alerts.send("LIVE KUPNO", f"{p.get('symbol') or p['mint'][:8]}: {self.mode} kupno ({self.key}) za {spent / LAMPORTS:.4f} SOL "
                             f"(${spent / LAMPORTS * su:.2f})", mint=p["mint"])

    def do_sell(self, q, now):
        p, s = q["pos"], q["strat"]
        if p not in s["open"]:
            return
        if not self.ex.live:
            return super().do_sell(q, now)
        lv = p["live"]
        if q.get("sig"):  # poprzednia proba wyslana bez potwierdzenia - najpierw jej wynik (nie sprzedajemy dwa razy)
            st = self.ex.status(q["sig"])
            if st == "ok":
                d = self.ex.deltas(q["sig"], p["mint"], WSOL) or {}
                return self.apply_sell(s, p, q, {"ok": True, "sig": q["sig"], **d}, q["amount"], now, q.get("final", False))
            if st is None and now - q.get("sig_ts", now) < self.a.pending_max_s:
                q["due"] = now + self.a.retry_every_s
                self.queue.append(q)
                return
            q.pop("sig", None)
        amount = min(q["amount"], lv["tokens_left"])
        final = p.get("closing") is not None and q["amount"] >= lv["tokens_left"]
        if final:
            bal = self.ex.token_balance(p["mint"])
            if bal is not None:
                amount = min(amount, bal)
        if amount <= 0:
            lv["tokens_left"] = 0
            return self.finish(s, p, q["reason"], now)
        q["final"] = final
        r = self.ex.swap(p["mint"], WSOL, amount, max_impact=self.a.max_sell_impact)
        if r.get("ok"):
            return self.apply_sell(s, p, q, r, amount, now, final)
        self.fail(p, "sprzedaż", r)
        q["tries"] = q.get("tries", 0) + 1
        if r.get("unknown") and r.get("sig"):
            q.update(sig=r["sig"], sig_ts=now)
        imp = r.get("impact")
        if imp is not None and imp >= self.a.dead_impact and q["tries"] >= self.a.dead_tries:
            return self.write_off(s, p, q, imp, now)
        q["due"] = now + (2 if q.get("emergency") and q["tries"] <= 5 else self.a.retry_every_s * min(q["tries"], 10))
        self.queue.append(q)

    def apply_sell(self, s, p, q, r, amount, now, final):
        lv = p["live"]
        sold = int(r.get("tokens_sold") or amount)
        got = int(r.get("sol_received", r.get("out_amount") or 0))
        lv["tokens_left"] = 0 if final else max(0, lv["tokens_left"] - sold)  # final = cala wlasna reszta (najwyzej saldo portfela)
        lv["sol_out"] += got
        lv["fills"].append({"ts": int(now), "side": "sprzedaż", "sol": got, "tokens": sold, "reason": q["reason"], "impact": r.get("impact"),
                            "route": r.get("route"), "sig": r.get("sig")})
        self.balance = (0.0, None)
        if lv["tokens_left"] <= 0:
            self.finish(s, p, q["reason"], now)

    def write_off(self, s, p, q, impact, now):
        """Martwa moneta: reszta tokenow odpisana na 0 (na zywo zostaja w portfelu - tools/live_cleanup.py)."""
        lv = p["live"]
        lv["fills"].append({"ts": int(now), "side": "odpis", "sol": 0, "tokens": lv["tokens_left"], "impact": impact, "route": None, "sig": None})
        lv["tokens_left"], lv["written_off"] = 0, True
        log(f"[live] {self.profile}: {p.get('symbol') or p['mint'][:8]} odpisana (wpływ {impact:.0%} po {q['tries']} próbach)")
        self.finish(s, p, q["reason"] + " (odpis - martwa moneta)", now)

    def finish(self, s, p, reason, now):
        lv = p["live"]
        lv["refund"] = lv.get("refund", 0) + (self.ex.close_empty(p["mint"]) if self.ex.live else 0)
        if p in s["open"]:
            self.close(s, p, reason, now)

    def close(self, s, p, reason, now):
        super().close(s, p, reason, now)
        lv = p["live"]
        if lv.get("refund"):  # kaucja konta tokena wraca do portfela
            add = lv["refund"] / LAMPORTS * self.sol_usd()
            lv["pnl_sol"] += lv["refund"]
            lv["pnl_usd"] = round(lv["pnl_usd"] + add, 4)
            lv["result"] = round(lv["pnl_sol"] / lv["sol_in"], 4) if lv["sol_in"] else None
            s["closed"][0].update(result=lv["result"])
            s["day_pnl"] += add

    def reconcile(self, now):
        """Kupna bez potwierdzenia: potwierdzone - faktyczne kwoty; odrzucone - pozycja usuwana; po --pending-max-s decyduje saldo."""
        s = self.st["strategies"][self.key]
        for x in list(self.lv["pending"]):
            p = next((q for q in s["open"] + s["closed"] if f"{q['mint']}:{q['entry_ts']}" == x["key"]), None)
            if not p:
                self.lv["pending"].remove(x)
                continue
            lv = p["live"]
            st = self.ex.status(x["sig"])
            if st is None and now - x["ts"] < self.a.pending_max_s:
                continue
            self.lv["pending"].remove(x)
            lv.pop("unconfirmed", None)
            if st == "ok":
                d = self.ex.deltas(x["sig"], WSOL, p["mint"]) or {}
                if d.get("out_amount"):
                    lv["tokens_left"] += d["out_amount"] - lv["tokens"]
                    lv["tokens"], lv["sol_in"] = d["out_amount"], d.get("sol_spent", lv["sol_in"])
                continue
            held = self.ex.token_balance(p["mint"]) if st is None else 0
            if held:
                lv["tokens"] = lv["tokens_left"] = held
                continue
            lv.update(tokens_left=0, sol_in=0, sol_out=0, failed_buy=True)
            if p in s["open"]:
                s["open"].remove(p)
            self.queue = [q for q in self.queue if q.get("pos") is not p]
            if self.alerts:
                self.alerts.send("LIVE BLAD", f"{p.get('symbol') or p['mint'][:8]}: kupno nie weszlo - pozycja usunieta", mint=p["mint"])

    def save(self, now):
        # stan (z kolejka ponawianych sprzedazy do wyswietlenia); wlasny plik podsumowania V3 nie jest potrzebny - pisze LiveRunner
        self.lv["retry"] = [{"key": f"{q['pos']['mint']}:{q['pos']['entry_ts']}", "mint": q["mint"], "symbol": q["pos"].get("symbol"),
                             "amount": q["amount"], "final": bool(q["pos"].get("closing")), "tries": q["tries"], "next": q["due"]}
                            for q in self.queue if q["kind"] == "sell" and q.get("tries")]
        summ = self.summary(now)
        self.watch = summ["watch"]
        st = {k: v for k, v in self.st.items()}
        import json
        import os
        self.state_path.with_suffix(".tmp").write_text(json.dumps(st), encoding="utf-8")
        os.replace(self.state_path.with_suffix(".tmp"), self.state_path)
        self.mem.prune(now)
        self.mem.save()

    def step(self):
        now = self.clock()
        if now - getattr(self, "v3mem_ts", 0) >= 3600:  # czarna lista z symulacji Bot V3
            self.v3mem_ts = now
            self.mem.merge_seed(self.dir / "wallet_memory.json")
        if self.ex.live:
            try:
                self.reconcile(now)
            except Exception as e:  # noqa: BLE001
                log(f"[live] {self.profile}: blad sprawdzania kupn: {type(e).__name__}: {e}")
        super().step()
