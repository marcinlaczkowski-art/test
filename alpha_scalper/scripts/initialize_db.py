"""Database schema initialization & SQL migration checker for Stage 0."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from config.settings import BASE_DIR, get_settings, mask_sensitive_text


def discover_sql_migrations(migrations_dir: Path | None = None) -> list[Path]:
    """Find ordered SQL migration files under `storage/migrations` (or supplied dir)."""
    target = migrations_dir or (BASE_DIR / "storage" / "migrations")
    if not target.exists():
        return []
    return sorted(p for p in target.glob("*.sql") if p.is_file())


def validate_sql_text(sql_text: str, filename: str) -> tuple[bool, list[str], int]:
    """Perform static SQL syntax checks (balanced quotes/parens, non-empty statements)."""
    errors: list[str] = []
    paren_depth = 0
    in_single = False
    in_double = False
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < n else ""
        if not in_single and not in_double and ch == "-" and nxt == "-":
            nl = sql_text.find("\n", i)
            i = n if nl == -1 else nl + 1
            continue
        if not in_single and not in_double and ch == "/" and nxt == "*":
            end = sql_text.find("*/", i + 2)
            if end == -1:
                errors.append(f"{filename}: unclosed block comment /*")
                break
            i = end + 2
            continue
        if ch == "'" and not in_double:
            if in_single and nxt == "'":
                i += 2
                continue
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth -= 1
                if paren_depth < 0:
                    errors.append(f"{filename}: unmatched closing parenthesis ')'")
                    break
        i += 1

    if in_single:
        errors.append(f"{filename}: unclosed single-quoted string")
    if in_double:
        errors.append(f"{filename}: unclosed double-quoted identifier")
    if paren_depth != 0:
        errors.append(f"{filename}: unbalanced parentheses (depth={paren_depth})")

    statements = [s.strip() for s in sql_text.split(";") if s.strip()]
    return len(errors) == 0, errors, len(statements)


async def _apply_migrations_async(dsn: str, files: list[Path], timeout_s: float) -> dict[str, Any]:
    import asyncpg

    conn = await asyncpg.connect(dsn=dsn, timeout=timeout_s)
    applied: list[str] = []
    try:
        for fp in files:
            sql_text = fp.read_text(encoding="utf-8")
            async with conn.transaction():
                await conn.execute(sql_text)
            applied.append(fp.name)
    finally:
        await conn.close()
    return {"applied_files": applied, "count": len(applied)}


def run_initialize_db(
    *,
    dry_run: bool = False,
    migrations_dir: Path | None = None,
) -> int:
    """Initialize Postgres schema or validate SQL syntax in `--dry-run` mode."""
    settings = get_settings()
    files = discover_sql_migrations(migrations_dir)
    masked_dsn = settings.DATABASE_CONFIG.masked_dsn()

    if not files:
        msg = {
            "status": "NO_MIGRATIONS_FOUND" if dry_run else "SKIPPED_NO_SQL",
            "dry_run": dry_run,
            "postgres_dsn": masked_dsn,
            "search_dir": str(migrations_dir or (BASE_DIR / "storage" / "migrations")),
        }
        print(json.dumps(msg, indent=2))
        return 0

    all_ok = True
    checked: list[dict[str, Any]] = []
    for fp in files:
        sql_text = fp.read_text(encoding="utf-8")
        ok, errs, stmt_count = validate_sql_text(sql_text, fp.name)
        checked.append({"file": fp.name, "valid": ok, "statements": stmt_count, "errors": errs})
        if not ok:
            all_ok = False

    if not all_ok:
        print(json.dumps({"status": "SQL_VALIDATION_FAILED", "files": checked}, indent=2))
        return 1

    if dry_run:
        print(
            json.dumps(
                {
                    "status": "DRY_RUN_OK",
                    "postgres_dsn": masked_dsn,
                    "files": checked,
                },
                indent=2,
            )
        )
        return 0

    try:
        res = asyncio.run(
            _apply_migrations_async(
                settings.DATABASE_CONFIG.dsn(),
                files,
                settings.DATABASE_CONFIG.command_timeout_s,
            )
        )
        print(json.dumps({"status": "MIGRATIONS_APPLIED", "postgres_dsn": masked_dsn, **res}, indent=2))
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "DB_INIT_FAILED",
                    "postgres_dsn": masked_dsn,
                    "error": mask_sensitive_text(str(exc)),
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Initialize Stage 0 PostgreSQL/TimescaleDB schema.")
    parser.add_argument("--dry-run", action="store_true", help="Validate SQL migrations without connecting.")
    parser.add_argument("--migrations-dir", type=Path, default=None, help="Override migrations SQL directory.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_initialize_db(dry_run=args.dry_run, migrations_dir=args.migrations_dir)


if __name__ == "__main__":
    raise SystemExit(main())
