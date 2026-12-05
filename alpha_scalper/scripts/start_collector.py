"""Graceful Stage 0 collector launcher with PID tracking and spool-flush stop sentinel."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from config.settings import get_settings, mask_sensitive_text


def _stop_sentinel_path(spool_dir: Path) -> Path:
    return spool_dir / "collector.stop"


def _pid_file_path(spool_dir: Path, pid_file: Path | None) -> Path:
    return pid_file or (spool_dir / "collector.pid")


def _run_mock_collector_loop(
    *,
    spool_dir: Path,
    stop_path: Path,
    duration_s: float | None,
    instance_id: str,
) -> int:
    """Run deterministic Stage 0 MOCK heartbeat + local spool writer until stop sentinel."""
    spool_dir.mkdir(parents=True, exist_ok=True)
    mock_file = spool_dir / "mock_collector_spool.jsonl"
    started = time.monotonic()
    seq = 0
    while True:
        if stop_path.exists():
            break
        if duration_s is not None and (time.monotonic() - started) >= duration_s:
            break
        seq += 1
        rec = {
            "seq": seq,
            "instance_id": instance_id,
            "mode": "MOCK",
            "ts_recv": datetime.now(UTC).isoformat(),
            "trading_enabled": False,
            "signing_enabled": False,
        }
        with mock_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        time.sleep(0.25)
    return 0


def run_start_collector(
    *,
    mode: Literal["MOCK", "LIVE_COLLECT"] | None = None,
    duration_s: float | None = None,
    pid_file: Path | None = None,
) -> int:
    """Start the Stage 0 market data collector in MOCK or LIVE_COLLECT mode."""
    settings = get_settings()
    eff_mode = mode or settings.COLLECTOR_CONFIG.mode
    spool_dir = settings.BUFFER_CONFIG.spool_dir
    spool_dir.mkdir(parents=True, exist_ok=True)

    stop_path = _stop_sentinel_path(spool_dir)
    if stop_path.exists():
        stop_path.unlink(missing_ok=True)

    pid_path = _pid_file_path(spool_dir, pid_file)
    pid_path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "mode": eff_mode,
                "instance_id": settings.COLLECTOR_CONFIG.instance_id,
                "started_at_utc": datetime.now(UTC).isoformat(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        stop_path.write_text(
            json.dumps({"reason": "SIGNAL", "ts_utc": datetime.now(UTC).isoformat()}),
            encoding="utf-8",
        )

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    try:
        # Lazy integration with sibling collector module if present
        for mod_name in ("data.collector", "data.pipeline", "collector.runner"):
            try:
                mod = importlib.import_module(mod_name)
                entry = getattr(mod, "run_collector", None)
                if callable(entry):
                    result = entry(settings=settings, mode=eff_mode, stop_file=stop_path, duration_s=duration_s)
                    if asyncio.iscoroutine(result):
                        return int(asyncio.run(result) or 0)
                    return int(result or 0)
            except ModuleNotFoundError:
                continue

        if eff_mode == "MOCK":
            return _run_mock_collector_loop(
                spool_dir=spool_dir,
                stop_path=stop_path,
                duration_s=duration_s,
                instance_id=settings.COLLECTOR_CONFIG.instance_id,
            )

        print(
            json.dumps(
                {
                    "status": "COLLECTOR_MODULE_NOT_AVAILABLE",
                    "mode": eff_mode,
                    "message": "Sibling live collector module not found; run with --mode MOCK or finalize data/collector.py.",
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(
            json.dumps({"status": "COLLECTOR_ERROR", "error": mask_sensitive_text(str(exc))}, indent=2),
            file=sys.stderr,
        )
        return 1
    finally:
        pid_path.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Start ALPHA SCALPER V2.1 Stage 0 collector.")
    parser.add_argument(
        "--mode",
        choices=["MOCK", "LIVE_COLLECT"],
        default=None,
        help="Collector mode (defaults to COLLECTOR_CONFIG.mode).",
    )
    parser.add_argument(
        "--duration-s",
        type=float,
        default=None,
        help="Optional bounded runtime in seconds (useful for smoke tests).",
    )
    parser.add_argument("--pid-file", type=Path, default=None, help="Optional PID file path.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_start_collector(mode=args.mode, duration_s=args.duration_s, pid_file=args.pid_file)


if __name__ == "__main__":
    raise SystemExit(main())
