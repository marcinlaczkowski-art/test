"""Signal graceful Stage 0 collector shutdown via stop sentinel in spool_dir."""

from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from config.settings import get_settings


def run_stop_collector(*, wait_s: float = 10.0, pid_file: Path | None = None) -> int:
    """Create `collector.stop` sentinel in `spool_dir` so unacked spool flushes before exit."""
    settings = get_settings()
    spool_dir = settings.BUFFER_CONFIG.spool_dir
    spool_dir.mkdir(parents=True, exist_ok=True)

    stop_path = spool_dir / "collector.stop"
    pid_path = pid_file or (spool_dir / "collector.pid")

    stop_path.write_text(
        json.dumps(
            {
                "action": "GRACEFUL_STOP_FLUSH_SPOOL",
                "requested_at_utc": datetime.now(UTC).isoformat(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    deadline = time.monotonic() + max(0.0, wait_s)
    while pid_path.exists() and time.monotonic() < deadline:
        time.sleep(0.2)

    exited = not pid_path.exists()
    print(
        json.dumps(
            {
                "status": "STOPPED" if exited else "STOP_SIGNAL_SENT",
                "stop_sentinel": str(stop_path),
                "pid_file_present": pid_path.exists(),
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Gracefully stop Stage 0 collector via spool sentinel.")
    parser.add_argument("--wait-s", type=float, default=10.0, help="Seconds to wait for PID cleanup.")
    parser.add_argument("--pid-file", type=Path, default=None, help="Optional PID file path.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_stop_collector(wait_s=args.wait_s, pid_file=args.pid_file)


if __name__ == "__main__":
    raise SystemExit(main())
