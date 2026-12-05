"""Mandatory Tests 10 & 12 — Stage 0 Security Hard Locks, Secret Masking & Zero Impact."""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from config.settings import (
    DatabaseConfig,
    HeliusConfig,
    LifecycleConfig,
    LoggingConfig,
    RedisConfig,
    SecretMaskingFilter,
    Settings,
    SolanaRpcConfig,
    TimestampConfig,
    mask_sensitive_text,
)
from data.helius_websocket_adapter import HeliusWebSocketAdapter
from data.rpc_backfill import RpcBackfill
from tests.conftest import ALPHA_SCALPER_ROOT, REPO_ROOT

# ---------------------------------------------------------------------------
# Test 10 — Security, Secret Masking & Stage 0 Hard Locks
# ---------------------------------------------------------------------------


def test_stage0_trading_and_signing_hard_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test 10a: TRADING_ENABLED and SIGNING_ENABLED default False and reject any truthy value."""
    monkeypatch.delenv("TRADING_ENABLED", raising=False)
    monkeypatch.delenv("SIGNING_ENABLED", raising=False)

    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.TRADING_ENABLED is False
    assert s.SIGNING_ENABLED is False
    assert s.LIFECYCLE_CONFIG.observe_from_creation is True
    assert s.TIMESTAMP_CONFIG.allow_synthetic_availability_ts is False
    assert s.SOLANA_RPC_CONFIG.allow_direct_pumpfun_frontend_api is False
    assert s.LOGGING_CONFIG.mask_secrets is True

    for bad_val in (True, "true", "True", "1", 1, "yes"):
        with pytest.raises(ValidationError, match="STAGE_0_HARD_LOCK"):
            Settings(_env_file=None, TRADING_ENABLED=bad_val)  # type: ignore[call-arg, arg-type]
        with pytest.raises(ValidationError, match="STAGE_0_HARD_LOCK"):
            Settings(_env_file=None, SIGNING_ENABLED=bad_val)  # type: ignore[call-arg, arg-type]

    with pytest.raises(ValidationError):
        LifecycleConfig(_env_file=None, observe_from_creation=False)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        TimestampConfig(_env_file=None, allow_synthetic_availability_ts=True)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        LoggingConfig(_env_file=None, mask_secrets=False)  # type: ignore[call-arg]


def test_secret_masking_filter_and_config_masking() -> None:
    """Test 10b: SecretMaskingFilter scrubs api-key=, Bearer, x-api-key, and DSN passwords."""
    filt = SecretMaskingFilter()

    dummy_key = "secret" + "-test-token-987654"
    samples = [
        (f"https://mainnet.helius-rpc.com/?api-key={dummy_key}", dummy_key),
        ("Authorization: Bearer super_secret_token_999", "super_secret_token_999"),
        ("header x-api-key: my_pp_secret_key", "my_pp_secret_key"),
        ("postgresql://alpha_user:pg_pass_xyz@127.0.0.1:15432/alpha_scalper", "pg_pass_xyz"),
        ("redis://:redis_pass_abc@127.0.0.1:6379/0", "redis_pass_abc"),
    ]
    for raw_msg, secret in samples:
        assert secret not in mask_sensitive_text(raw_msg)
        rec = logging.LogRecord(
            name="test.security",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Connect failed: %s",
            args=(raw_msg,),
            exc_info=None,
        )
        assert filt.filter(rec) is True
        formatted = rec.getMessage()
        assert secret not in formatted
        assert "***" in formatted

        rec_dict = logging.LogRecord(
            name="test.security",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="URL=%(url)s host=%(host)s",
            args=None,
            exc_info=None,
        )
        rec_dict.args = {"url": raw_msg, "host": "helius"}
        assert filt.filter(rec_dict) is True
        assert secret not in rec_dict.getMessage()
        assert isinstance(rec_dict.args, dict)
        assert secret not in str(rec_dict.args["url"])

    # Verify masked config helpers & adapters never expose raw secrets
    db_cfg = DatabaseConfig(
        _env_file=None,  # type: ignore[call-arg]
        password=SecretStr("top_secret_pg_pw"),
    )
    assert "top_secret_pg_pw" not in db_cfg.masked_dsn()

    rd_cfg = RedisConfig(
        _env_file=None,  # type: ignore[call-arg]
        password=SecretStr("top_secret_redis_pw"),
    )
    assert "top_secret_redis_pw" not in rd_cfg.masked_url()

    helius_cfg = HeliusConfig(
        _env_file=None,  # type: ignore[call-arg]
        solana_rpc=SecretStr("https://mainnet.helius-rpc.com/?api-key=secret-rpc-999"),
        solana_ws=SecretStr("wss://mainnet.helius-rpc.com/?api-key=secret-ws-999"),
    )
    ws_adapter = HeliusWebSocketAdapter(helius_cfg, mock_mode=True)
    rpc_bf = RpcBackfill(helius_cfg)
    assert "secret-ws-999" not in ws_adapter.masked_host()
    assert "secret-rpc-999" not in rpc_bf.masked_rpc_host()

    settings = Settings(_env_file=None, HELIUS_CONFIG=helius_cfg, DATABASE_CONFIG=db_cfg, REDIS_CONFIG=rd_cfg)  # type: ignore[call-arg]
    summary_text = str(settings.safe_summary())
    assert "top_secret_pg_pw" not in summary_text
    assert "top_secret_redis_pw" not in summary_text
    assert "secret-rpc-999" not in summary_text
    assert "secret-ws-999" not in summary_text


def test_repo_security_scan_no_keys_no_env_tracked_no_execution_dirs() -> None:
    """Test 10c: Scan repo files for private keys, real API keys, tracked .env, or execution/risk dirs."""
    # No execution/ or risk/ directories in Stage 0
    for dir_path in ALPHA_SCALPER_ROOT.rglob("*"):
        if dir_path.is_dir():
            assert dir_path.name not in ("execution", "risk"), f"Forbidden Stage 0 dir: {dir_path}"

    # Scan all relevant files in alpha_scalper/ and .github/workflows/alpha_*.yml
    target_exts = {".py", ".sql", ".yml", ".yaml", ".md", ".toml", ".example"}
    files_to_scan: list[Path] = [
        p
        for p in ALPHA_SCALPER_ROOT.rglob("*")
        if p.is_file()
        and (p.suffix in target_exts or p.name.endswith(".example"))
        and "__pycache__" not in p.parts
        and ".ruff_cache" not in p.parts
        and ".pytest_cache" not in p.parts
    ]
    workflows_dir = REPO_ROOT / ".github" / "workflows"
    if workflows_dir.exists():
        files_to_scan.extend(sorted(workflows_dir.glob("alpha_*.yml")))

    private_key_re = re.compile(r"-----BEGIN (?:[A-Z ]*?)PRIVATE KEY-----")
    solana_keypair_re = re.compile(r"\[\s*(?:\d{1,3}\s*,\s*){63}\d{1,3}\s*\]")
    real_api_key_re = re.compile(r"api[-_]?key=[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
    hardcoded_key_re = re.compile(r"api[-_]?key=[A-Za-z0-9_-]{20,}", re.IGNORECASE)

    for fp in files_to_scan:
        content = fp.read_text(encoding="utf-8", errors="replace")
        assert not private_key_re.search(content), f"Private key header found in {fp}"
        assert not solana_keypair_re.search(content), f"Solana 64-byte keypair array found in {fp}"
        assert not real_api_key_re.search(content), f"Real UUID api-key found in {fp}"
        assert not hardcoded_key_re.search(content), f"Hardcoded long api-key found in {fp}"

    # Ensure no .env file is tracked by git
    if (REPO_ROOT / ".git").exists():
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        for rel in tracked:
            name = Path(rel).name
            assert name != ".env", f"Tracked .env file forbidden: {rel}"
            assert not (name.endswith(".env") and not name.endswith(".example")), (
                f"Tracked env secret file forbidden: {rel}"
            )


# ---------------------------------------------------------------------------
# Test 12 — Zero Impact on Existing Production/Research System
# ---------------------------------------------------------------------------


def test_forbid_direct_pumpfun_frontend_api_and_zero_impact_on_existing_repo() -> None:
    """Test 12: Direct frontend-api-v3 forbidden; zero git diff outside alpha_scalper & alpha_*.yml."""
    for truthy in (True, "true", "True", "1", 1, "yes"):
        with pytest.raises(ValidationError, match="frontend-api-v3.pump.fun"):
            SolanaRpcConfig(_env_file=None, allow_direct_pumpfun_frontend_api=truthy)  # type: ignore[call-arg, arg-type]

    # Legacy folders and production files must still exist untouched
    for expected_path in (
        REPO_ROOT / "PUMPFUN_ALPHA_RESEARCH_V1",
        REPO_ROOT / "PUMPFUN_ALPHA_RESEARCH_V2",
        REPO_ROOT / "PUMPFUN_ALPHA_RESEARCH_V2_1",
        REPO_ROOT / "PUMPFUN_ALPHA_RESEARCH_V2_2",
        REPO_ROOT / "docker-compose.yml",
        REPO_ROOT / "deploy" / "nginx.conf",
        REPO_ROOT / ".github" / "workflows" / "deploy.yml",
        REPO_ROOT / ".github" / "workflows" / "diag.yml",
    ):
        assert expected_path.exists(), f"Missing existing repo artifact: {expected_path}"

    if (REPO_ROOT / ".git").exists():
        proc = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        changed = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        disallowed = [
            p
            for p in changed
            if not (p.startswith("alpha_scalper/") or p.startswith(".github/workflows/alpha_"))
        ]
        assert disallowed == [], f"Unexpected modifications outside alpha_scalper/: {disallowed}"
