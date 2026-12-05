"""Helius WebSocket credit guard: billed by data volume (2 credits / 0.1 MB), hard daily budget persisted on disk."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from config.settings import HeliusConfig
from data.helius_websocket_adapter import CreditBudgetExhaustedError, HeliusWebSocketAdapter


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class _Transport:
    def __init__(self, frames: list[str]) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def recv(self) -> str:
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)

    async def close(self) -> None:
        return None


def _frame(i: int, pad: int) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "logsNotification",
            "params": {
                "subscription": 1,
                "result": {"context": {"slot": 100 + i}, "value": {"signature": f"sig{i}", "logs": ["x" * pad]}},
            },
        }
    )


def _cfg(tmp_path: Path, **kw: Any) -> HeliusConfig:
    return HeliusConfig(
        _env_file=None,  # type: ignore[call-arg]
        solana_ws=SecretStr("wss://mainnet.helius-rpc.com/?api-key=test-masked"),
        ws_program_subscribe_enabled=True,
        credit_ledger_path=tmp_path / "ledger.json",
        **kw,
    )


def test_credits_follow_bytes_not_notifications(tmp_path: Path) -> None:
    clock = _Clock()
    ws = HeliusWebSocketAdapter(_cfg(tmp_path), mock_mode=False, clock=clock)
    big = _frame(1, 99_000)  # ~0.1 MB -> 2 credits
    ws.handle_raw_message(big)
    assert 1.9 < ws.metrics.credits_used_today < 2.1
    for i in range(100):  # 100 tiny notifications cost far less than 100 credits
        ws.handle_raw_message(_frame(i, 10))
    assert ws.metrics.credits_used_today < 2.5
    # measured full program stream ~25 MB/min -> ~30k credits/h (not ~1M as with 1 credit/notification)
    ws2 = HeliusWebSocketAdapter(_cfg(tmp_path / "b", max_credits_per_day_guard=0), mock_mode=False, clock=clock)
    for i in range(250):
        ws2.handle_raw_message(_frame(i, 99_900))
    assert 28_000 < ws2.metrics.estimated_credits_per_hour < 32_000
    assert not ws2.metrics.credits_guard_tripped


@pytest.mark.asyncio
async def test_daily_budget_stops_stream_and_persists_across_restart(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, max_credits_per_day_guard=10)
    frames = [_frame(i, 99_000) for i in range(20)]  # ~1.98 credits each (0.099 MB)
    tr = _Transport(frames)
    ws = HeliusWebSocketAdapter(cfg, mock_mode=False, transport_factory=lambda _u: tr, clock=_Clock())
    got = [ev async for ev in ws.stream_events()]
    # the frame that crosses the budget is already paid for and kept; nothing after it is read
    assert ws.metrics.daily_guard_tripped and len(got) == 6 and len(tr.frames) == 14
    assert any(e.event_type == "CREDIT_DAILY_BUDGET_EXHAUSTED" for e in ws.metrics.dq_events)
    led = json.loads((tmp_path / "ledger.json").read_text(encoding="utf-8"))
    assert led["credits"] >= 10
    # new process (container restart): refuses to open a metered connection the same UTC day
    ws_restart = HeliusWebSocketAdapter(cfg, mock_mode=False, transport_factory=lambda _u: _Transport([]), clock=_Clock())
    with pytest.raises(CreditBudgetExhaustedError):
        await ws_restart.connect()


def test_new_utc_day_resets_budget(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, max_credits_per_day_guard=10)
    (tmp_path / "ledger.json").write_text(json.dumps({"day": "2000-01-01", "credits": 999}), encoding="utf-8")
    ws = HeliusWebSocketAdapter(cfg, mock_mode=False, clock=_Clock())
    assert not ws.daily_budget_exhausted() and ws.metrics.credits_used_today == 0


def test_hourly_guard_trips_on_data_volume(tmp_path: Path) -> None:
    ws = HeliusWebSocketAdapter(
        _cfg(tmp_path, max_credits_per_hour_guard=1_000, max_credits_per_day_guard=0), mock_mode=False, clock=_Clock()
    )
    for i in range(10):  # 10 x 0.1 MB in one minute -> 20 credits/min -> 1200/h > 1000
        ws.handle_raw_message(_frame(i, 99_900))
    assert ws.metrics.credits_guard_tripped
    assert any(e.event_type == "CREDIT_GUARD_EXCEEDED" for e in ws.metrics.dq_events)


def test_mock_mode_is_not_metered(tmp_path: Path) -> None:
    ws = HeliusWebSocketAdapter(_cfg(tmp_path, max_credits_per_day_guard=1), mock_mode=True, clock=_Clock())
    for i in range(5):
        ws.handle_raw_message(_frame(i, 99_000))
    assert ws.metrics.credits_used_today == 0 and not ws.metrics.credits_guard_tripped
    assert not (tmp_path / "ledger.json").exists()
