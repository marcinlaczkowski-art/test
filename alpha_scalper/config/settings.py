"""Pydantic v2 Settings for ALPHA SCALPER V2.1 — Stage 0.

Enforces Stage 0 hard locks (`TRADING_ENABLED=False`, `SIGNING_ENABLED=False`),
rate budgets protecting co-located PUMPFUN_ALPHA_RESEARCH services, and strict
secret masking so API keys, passwords, and tokens never leak to logs or stdout.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(api[-_]?key=)[^&\"'\s]+", re.IGNORECASE), r"\1***"),
    (re.compile(r"(x-api-key[\":=\s]+)[A-Za-z0-9._-]+", re.IGNORECASE), r"\1***"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]+", re.IGNORECASE), r"\1***"),
    (re.compile(r"(token=)[^&\"'\s]+", re.IGNORECASE), r"\1***"),
    (re.compile(r"((?:postgres(?:ql)?|redis|rediss)://[^:\s/]*:)[^@\s]+(@)", re.IGNORECASE), r"\1***\2"),
    (re.compile(r"(password[\":=\s]+)[^&\"',\s]+", re.IGNORECASE), r"\1***"),
)


def mask_sensitive_text(text: str) -> str:
    """Mask API keys, bearer tokens, URL query keys, and DSN passwords."""
    if not text:
        return text
    masked = text
    for pattern, repl in _SECRET_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


def secret_length(secret: SecretStr | str | None) -> int:
    """Return length of a secret safely without ever exposing its value."""
    if secret is None:
        return 0
    if isinstance(secret, SecretStr):
        return len(secret.get_secret_value())
    return len(secret)


class SecretMaskingFilter(logging.Filter):
    """Logging filter that scrubs credentials from log messages and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = mask_sensitive_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: mask_sensitive_text(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    mask_sensitive_text(a) if isinstance(a, str) else a for a in record.args
                )
        return True


def configure_safe_logging(level: str = "INFO") -> None:
    """Configure root logger with UTC timestamps and SecretMaskingFilter."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not any(isinstance(f, SecretMaskingFilter) for f in root.filters):
        root.addFilter(SecretMaskingFilter())
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.addFilter(SecretMaskingFilter())
        formatter = logging.Formatter(
            fmt="%(asctime)sZ | %(levelname)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
        import time

        formatter.converter = time.gmtime
        handler.setFormatter(formatter)
        root.addHandler(handler)
    else:
        for h in root.handlers:
            if not any(isinstance(f, SecretMaskingFilter) for f in h.filters):
                h.addFilter(SecretMaskingFilter())


class _BaseGroupSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )


class DatabaseConfig(_BaseGroupSettings):
    host: str = Field(default="127.0.0.1", validation_alias=AliasChoices("POSTGRES_HOST", "DB_HOST"))
    port: int = Field(default=15432, validation_alias=AliasChoices("POSTGRES_PORT", "DB_PORT"))
    database: str = Field(default="alpha_scalper", validation_alias=AliasChoices("POSTGRES_DB", "DB_NAME"))
    user: str = Field(default="alpha_reader_writer", validation_alias=AliasChoices("POSTGRES_USER", "DB_USER"))
    password: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("POSTGRES_PASSWORD", "DB_PASSWORD"),
    )
    min_pool_size: int = Field(default=2, ge=1, le=32, validation_alias="POSTGRES_MIN_POOL")
    max_pool_size: int = Field(default=10, ge=1, le=64, validation_alias="POSTGRES_MAX_POOL")
    command_timeout_s: float = Field(default=30.0, gt=0.0, validation_alias="POSTGRES_COMMAND_TIMEOUT_S")
    raw_events_retention_days: int = Field(default=14, ge=1, validation_alias="RAW_EVENTS_RETENTION_DAYS")
    raw_events_compress_after_days: int = Field(default=1, ge=1, validation_alias="RAW_EVENTS_COMPRESS_DAYS")

    def dsn(self) -> str:
        pw = self.password.get_secret_value()
        auth = f"{self.user}:{pw}@" if pw else f"{self.user}@"
        return f"postgresql://{auth}{self.host}:{self.port}/{self.database}"

    def masked_dsn(self) -> str:
        return mask_sensitive_text(self.dsn())


class RedisConfig(_BaseGroupSettings):
    host: str = Field(default="127.0.0.1", validation_alias="REDIS_HOST")
    port: int = Field(default=6379, validation_alias="REDIS_PORT")
    password: SecretStr = Field(default=SecretStr(""), validation_alias="REDIS_PASSWORD")
    db: int = Field(default=0, ge=0, le=15, validation_alias="REDIS_DB")
    socket_timeout_s: float = Field(default=5.0, gt=0.0, validation_alias="REDIS_SOCKET_TIMEOUT_S")

    def url(self) -> str:
        pw = self.password.get_secret_value()
        auth = f":{pw}@" if pw else ""
        return f"redis://{auth}{self.host}:{self.port}/{self.db}"

    def masked_url(self) -> str:
        return mask_sensitive_text(self.url())


class HeliusConfig(_BaseGroupSettings):
    """Helius configuration matching existing server env names SOLANA_RPC & SOLANA_WS."""

    solana_rpc: SecretStr = Field(default=SecretStr(""), validation_alias="SOLANA_RPC")
    solana_ws: SecretStr = Field(default=SecretStr(""), validation_alias="SOLANA_WS")
    laserstream_endpoint: str = Field(default="", validation_alias="HELIUS_LASERSTREAM_ENDPOINT")
    laserstream_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="HELIUS_LASERSTREAM_TOKEN",
    )
    max_rps_budget: float = Field(default=4.0, gt=0.0, le=50.0, validation_alias="HELIUS_MAX_RPS_BUDGET")
    ws_program_subscribe_enabled: bool = Field(
        default=False,
        validation_alias="HELIUS_WS_PROGRAM_SUBSCRIBE_ENABLED",
    )
    max_credits_per_hour_guard: int = Field(
        default=150_000,
        ge=1_000,
        validation_alias="HELIUS_MAX_CREDITS_PER_HOUR",
    )
    # Helius bills Standard WebSocket by data volume: 2 credits per 0.1 MB (helius.dev pricing, Dec 2026).
    # Program-wide pump.fun logsSubscribe measured 4.12.2026: ~25 MB/min = ~500 credits/min = ~30k/h.
    ws_credits_per_100kb: float = Field(default=2.0, gt=0.0, validation_alias="HELIUS_WS_CREDITS_PER_100KB")
    # Hard daily budget for THIS collector (the pumpfun services share the same Helius account).
    max_credits_per_day_guard: int = Field(default=20_000, ge=0, validation_alias="HELIUS_MAX_CREDITS_PER_DAY")
    credit_ledger_path: Path = Field(
        default=BASE_DIR / "data_store" / "spool" / "helius_ws_credit_ledger.json",
        validation_alias="HELIUS_CREDIT_LEDGER_PATH",
    )

    @property
    def rpc_key_len(self) -> int:
        return secret_length(self.solana_rpc)

    @property
    def ws_key_len(self) -> int:
        return secret_length(self.solana_ws)

    @property
    def laserstream_token_len(self) -> int:
        return secret_length(self.laserstream_token)


class PumpPortalConfig(_BaseGroupSettings):
    ws_url: str = Field(default="wss://pumpportal.fun/api/data", validation_alias="PUMPPORTAL_WS_URL")
    api_key: SecretStr = Field(default=SecretStr(""), validation_alias="PUMPPORTAL_API_KEY")
    subscribe_new_token: bool = Field(default=True, validation_alias="PUMPPORTAL_SUB_NEW_TOKEN")
    subscribe_migration: bool = Field(default=True, validation_alias="PUMPPORTAL_SUB_MIGRATION")
    max_watched_token_trades: int = Field(default=200, ge=0, le=2000, validation_alias="PUMPPORTAL_MAX_TOKENS")
    ping_interval_s: float = Field(default=20.0, gt=1.0, validation_alias="PUMPPORTAL_PING_INTERVAL_S")

    @property
    def api_key_len(self) -> int:
        return secret_length(self.api_key)


class SolanaRpcConfig(_BaseGroupSettings):
    backfill_max_rps_budget: float = Field(default=2.0, gt=0.0, le=25.0, validation_alias="RPC_BACKFILL_MAX_RPS")
    max_signatures_per_gap: int = Field(default=500, ge=1, le=5000, validation_alias="RPC_MAX_SIGS_PER_GAP")
    max_slot_span_per_gap: int = Field(default=1500, ge=1, le=50_000, validation_alias="RPC_MAX_SLOT_SPAN")
    request_timeout_s: float = Field(default=15.0, gt=0.5, validation_alias="RPC_REQUEST_TIMEOUT_S")
    pf_proxy_base_url: str = Field(default="http://127.0.0.1:8095", validation_alias="PF_PROXY_BASE_URL")
    pf_proxy_max_rps_budget: float = Field(
        default=0.5,
        gt=0.0,
        le=1.5,
        validation_alias="PF_PROXY_MAX_RPS_BUDGET",
    )
    allow_direct_pumpfun_frontend_api: bool = Field(default=False)

    @field_validator("allow_direct_pumpfun_frontend_api", mode="before")
    @classmethod
    def _forbid_direct_pumpfun_api(cls, v: Any) -> bool:
        if v in (True, "true", "True", "1", 1, "yes"):
            raise ValueError(
                "Direct calls to frontend-api-v3.pump.fun are forbidden (1A.4 IP-wide 429 risk); "
                "use pfproxy with PF_PROXY_MAX_RPS_BUDGET."
            )
        return False


class CollectorConfig(_BaseGroupSettings):
    mode: Literal["MOCK", "LIVE_COLLECT"] = Field(default="MOCK", validation_alias="COLLECTOR_MODE")
    instance_id: str = Field(default="alpha-collector-01", validation_alias="COLLECTOR_INSTANCE_ID")
    max_active_subscriptions: int = Field(default=500, ge=1, le=10_000, validation_alias="MAX_ACTIVE_SUBSCRIPTIONS")
    batch_size: int = Field(default=250, ge=1, le=5000, validation_alias="COLLECTOR_BATCH_SIZE")
    flush_interval_ms: int = Field(default=500, ge=50, le=30_000, validation_alias="COLLECTOR_FLUSH_MS")
    retry_count: int = Field(default=5, ge=0, le=50, validation_alias="COLLECTOR_RETRY_COUNT")
    timeout_s: float = Field(default=15.0, gt=0.5, validation_alias="COLLECTOR_TIMEOUT_S")
    reconnect_delay_s: float = Field(default=2.0, gt=0.1, validation_alias="COLLECTOR_RECONNECT_DELAY_S")
    reconnect_max_delay_s: float = Field(default=60.0, gt=1.0, validation_alias="COLLECTOR_RECONNECT_MAX_DELAY_S")
    healthcheck_interval_s: float = Field(default=15.0, gt=1.0, validation_alias="HEALTHCHECK_INTERVAL_S")
    coverage_report_interval_s: float = Field(default=300.0, gt=5.0, validation_alias="COVERAGE_INTERVAL_S")


class LifecycleConfig(_BaseGroupSettings):
    observe_from_creation: bool = Field(default=True)
    analytic_curve_20pct_threshold: Decimal = Field(default=Decimal("20.0"), validation_alias="CURVE_ANALYTIC_20PCT")
    primary_band_min_pct: Decimal = Field(default=Decimal("25.0"), validation_alias="CURVE_PRIMARY_MIN_PCT")
    primary_band_max_pct: Decimal = Field(default=Decimal("85.0"), validation_alias="CURVE_PRIMARY_MAX_PCT")
    late_band_min_pct: Decimal = Field(default=Decimal("85.0"), validation_alias="CURVE_LATE_MIN_PCT")
    late_band_max_pct: Decimal = Field(default=Decimal("100.0"), validation_alias="CURVE_LATE_MAX_PCT")
    inactivity_timeout_s: int = Field(default=7200, ge=60, validation_alias="TOKEN_INACTIVITY_TIMEOUT_S")
    max_observation_horizon_s: int = Field(default=86_400, ge=300, validation_alias="TOKEN_MAX_OBSERVATION_S")

    @field_validator("observe_from_creation", mode="before")
    @classmethod
    def _enforce_full_observation(cls, v: Any) -> bool:
        if v in (False, "false", "False", "0", 0, "no"):
            raise ValueError(
                "Section 6.4 violation: observe_from_creation must be True (20% is an analytic "
                "threshold only, never a collection filter)."
            )
        return True


class TimestampConfig(_BaseGroupSettings):
    require_utc: bool = Field(default=True)
    allow_synthetic_availability_ts: bool = Field(default=False)
    default_commitment: Literal["processed", "confirmed", "finalized"] = Field(
        default="confirmed",
        validation_alias="DEFAULT_COMMITMENT",
    )

    @field_validator("allow_synthetic_availability_ts", mode="before")
    @classmethod
    def _forbid_synthetic_availability(cls, v: Any) -> bool:
        if v in (True, "true", "True", "1", 1, "yes"):
            raise ValueError("Section 3.1 / 8 violation: synthetic availability_ts is strictly forbidden.")
        return False


class BufferConfig(_BaseGroupSettings):
    spool_dir: Path = Field(default=BASE_DIR / "data_store" / "spool", validation_alias="SPOOL_DIR")
    max_spool_disk_mb: int = Field(default=1024, ge=16, le=65_536, validation_alias="MAX_SPOOL_DISK_MB")
    min_free_disk_mb: int = Field(default=4096, ge=128, validation_alias="MIN_FREE_DISK_MB")
    segment_max_mb: int = Field(default=32, ge=1, le=512, validation_alias="SPOOL_SEGMENT_MAX_MB")
    fsync_every_n: int = Field(default=50, ge=1, le=10_000, validation_alias="SPOOL_FSYNC_EVERY_N")


class ResearchConfig(_BaseGroupSettings):
    output_dir: Path = Field(default=BASE_DIR / "data_store" / "research", validation_alias="RESEARCH_OUTPUT_DIR")
    export_dir: Path = Field(default=BASE_DIR / "data_store" / "exports", validation_alias="EXPORT_DIR")
    pre_event_windows_min: tuple[int, ...] = (30, 15, 10, 5, 1)
    bar_intervals_sec: tuple[int, ...] = (15, 60, 300)
    outcome_horizons_min: tuple[int, ...] = (1, 5, 15, 30, 60)
    pump_50_pct: float = Field(default=0.50, gt=0.0, validation_alias="OUTCOME_PUMP_50")
    pump_100_pct: float = Field(default=1.00, gt=0.0, validation_alias="OUTCOME_PUMP_100")
    pump_300_pct: float = Field(default=3.00, gt=0.0, validation_alias="OUTCOME_PUMP_300")
    dump_pct: float = Field(default=-0.35, lt=0.0, validation_alias="OUTCOME_DUMP_PCT")
    stagnation_band_pct: float = Field(default=0.10, gt=0.0, validation_alias="OUTCOME_STAGNATION_BAND")
    failed_breakout_min_mfe_pct: float = Field(default=0.25, gt=0.0, validation_alias="OUTCOME_FAILED_BREAKOUT_MFE")
    failed_breakout_end_max_pct: float = Field(default=-0.05, validation_alias="OUTCOME_FAILED_BREAKOUT_END")
    liquidity_loss_pct: float = Field(default=-0.70, lt=0.0, validation_alias="OUTCOME_LIQUIDITY_LOSS_PCT")
    execution_delay_seconds: float = Field(default=3.0, ge=0.0, le=30.0, validation_alias="EXEC_SIM_DELAY_S")
    network_plus_tip_fee_sol: Decimal = Field(
        default=Decimal("0.00011"),
        ge=Decimal("0"),
        validation_alias="EXEC_SIM_TX_FEE_SOL",
    )
    sim_trade_size_sol: Decimal = Field(
        default=Decimal("0.10"),
        gt=Decimal("0"),
        validation_alias="EXEC_SIM_STAKE_SOL",
    )
    bootstrap_iterations: int = Field(default=500, ge=50, le=10_000, validation_alias="RESEARCH_BOOTSTRAP_ITERS")
    random_seed: int = Field(default=42, validation_alias="RESEARCH_SEED")


class LoggingConfig(_BaseGroupSettings):
    level: str = Field(default="INFO", validation_alias="LOG_LEVEL")
    log_dir: Path = Field(default=BASE_DIR / "logs", validation_alias="LOG_DIR")
    json_logs: bool = Field(default=True, validation_alias="JSON_LOGS")
    mask_secrets: bool = Field(default=True)

    @field_validator("mask_secrets", mode="before")
    @classmethod
    def _enforce_secret_masking(cls, v: Any) -> bool:
        if v in (False, "false", "False", "0", 0, "no"):
            raise ValueError("Secret masking cannot be disabled in a public repository.")
        return True


class LegacyImportConfig(_BaseGroupSettings):
    export_index_url: str = Field(
        default="https://pumpfun.agentlead.cloud/live/export/index.json",
        validation_alias="LEGACY_EXPORT_INDEX_URL",
    )
    unpack_root_dir: Path = Field(
        default=BASE_DIR / "data_store" / "legacy_unpacked",
        validation_alias="LEGACY_UNPACK_DIR",
    )
    exclude_pre_dec5_fictional_fills: bool = Field(default=True)
    fictional_paper_cutoff_utc: str = Field(default="2026-12-05T00:00:00Z")


class Settings(_BaseGroupSettings):
    """Root settings aggregating all 12 required Stage 0 configuration groups."""

    TRADING_ENABLED: bool = Field(default=False, validation_alias="TRADING_ENABLED")
    SIGNING_ENABLED: bool = Field(default=False, validation_alias="SIGNING_ENABLED")

    DATABASE_CONFIG: DatabaseConfig = Field(default_factory=DatabaseConfig)
    REDIS_CONFIG: RedisConfig = Field(default_factory=RedisConfig)
    HELIUS_CONFIG: HeliusConfig = Field(default_factory=HeliusConfig)
    PUMPPORTAL_CONFIG: PumpPortalConfig = Field(default_factory=PumpPortalConfig)
    SOLANA_RPC_CONFIG: SolanaRpcConfig = Field(default_factory=SolanaRpcConfig)
    COLLECTOR_CONFIG: CollectorConfig = Field(default_factory=CollectorConfig)
    LIFECYCLE_CONFIG: LifecycleConfig = Field(default_factory=LifecycleConfig)
    TIMESTAMP_CONFIG: TimestampConfig = Field(default_factory=TimestampConfig)
    BUFFER_CONFIG: BufferConfig = Field(default_factory=BufferConfig)
    RESEARCH_CONFIG: ResearchConfig = Field(default_factory=ResearchConfig)
    LOGGING_CONFIG: LoggingConfig = Field(default_factory=LoggingConfig)
    LEGACY_IMPORT_CONFIG: LegacyImportConfig = Field(default_factory=LegacyImportConfig)

    @field_validator("TRADING_ENABLED", "SIGNING_ENABLED", mode="before")
    @classmethod
    def _lock_stage0_no_trading(cls, v: Any) -> bool:
        if v not in (False, "false", "False", "0", 0, "", None, "no", "NO"):
            raise ValueError(
                "STAGE_0_HARD_LOCK: TRADING_ENABLED and SIGNING_ENABLED must remain False in Stage 0."
            )
        return False

    @model_validator(mode="after")
    def _validate_stage0_invariants(self) -> Settings:
        if self.TRADING_ENABLED or self.SIGNING_ENABLED:
            raise ValueError("STAGE_0_HARD_LOCK: trading and signing are disabled in Stage 0.")
        return self

    def safe_summary(self) -> dict[str, Any]:
        """Return a diagnostic summary with key lengths only (zero secret values)."""
        return {
            "stage": 0,
            "trading_enabled": self.TRADING_ENABLED,
            "signing_enabled": self.SIGNING_ENABLED,
            "collector_mode": self.COLLECTOR_CONFIG.mode,
            "postgres_dsn": self.DATABASE_CONFIG.masked_dsn(),
            "redis_url": self.REDIS_CONFIG.masked_url(),
            "solana_rpc_len": self.HELIUS_CONFIG.rpc_key_len,
            "solana_ws_len": self.HELIUS_CONFIG.ws_key_len,
            "laserstream_token_len": self.HELIUS_CONFIG.laserstream_token_len,
            "pumpportal_api_key_len": self.PUMPPORTAL_CONFIG.api_key_len,
            "helius_max_rps_budget": self.HELIUS_CONFIG.max_rps_budget,
            "pf_proxy_max_rps_budget": self.SOLANA_RPC_CONFIG.pf_proxy_max_rps_budget,
            "spool_dir": str(self.BUFFER_CONFIG.spool_dir),
            "max_spool_disk_mb": self.BUFFER_CONFIG.max_spool_disk_mb,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached validated Stage 0 Settings instance."""
    configure_safe_logging()
    return Settings()
