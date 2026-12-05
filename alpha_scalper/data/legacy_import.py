"""Safe importer for legacy `PUMPFUN_ALPHA_RESEARCH_V2_2` daily export archives.

Handles `.tar.gz` archives (safely extracted via `filter="data"` into an isolated
temporary directory) or already-unpacked export directories containing:
- `migrations/**/*.json.gz` and `migrations_late/**/*.json.gz`
- `ticks/**/*.csv`
- `paths/**/quotes.jsonl`
- `paths/**/decisions.jsonl`

Strict Stage 0 guarantees:
- All imported records carry `IngestMode.BACKFILL` and `availability_ts=None`.
- Bonding Curve (`pump`) and PumpSwap (`pool` / `pump_amm`) markets remain strictly separated.
- Non-WSOL `quote_mint` rows keep `price_in_sol=None`, `sol_equivalent_ui=None` unless
  explicitly converted, and receive `DataQualityFlag.NON_WSOL_QUOTE`.
- API trader addresses go into `trader_api`, never `trader` (on-chain signer).
- Pre-`2026-12-05T00:00:00Z` fictional paper fills in `decisions.jsonl` are flagged
  `audit_only=True` & `excluded_from_outcome_labels=True` so they NEVER enter outcome labels.
"""

from __future__ import annotations

import csv
import gzip
import json
import shutil
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from config.settings import LegacyImportConfig
from data.idl_registry import DECODER_VERSION
from data.models import (
    CanonicalEventKey,
    CommitmentLevel,
    DataQualityFlag,
    IngestMode,
    MarketInstanceModel,
    MarketState,
    MarketType,
    SwapEventModel,
    SwapSide,
    TokenModel,
)
from data.program_registry import (
    METEORA_DAMM_V2_PROGRAM_ID,
    METEORA_DBC_PROGRAM_ID,
    PUMP_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
    RAYDIUM_CPMM_PROGRAM_ID,
    SOL_QUOTE_MINTS,
    WSOL_MINT,
)

_VENUE_TO_MARKET_TYPE: dict[str, MarketType] = {
    "pump": MarketType.PUMP_BONDING_CURVE,
    "pump_amm": MarketType.PUMPSWAP_AMM,
    "pumpswap": MarketType.PUMPSWAP_AMM,
    "meteora_damm_v2": MarketType.METEORA_DAMM_V2,
    "meteora_dbc": MarketType.METEORA_DBC,
    "raydium_cpmm": MarketType.RAYDIUM_CPMM,
    "raydium_launchpad": MarketType.RAYDIUM_LAUNCHPAD,
}

_VENUE_TO_PROGRAM_ID: dict[MarketType, str] = {
    MarketType.PUMP_BONDING_CURVE: PUMP_PROGRAM_ID,
    MarketType.PUMPSWAP_AMM: PUMPSWAP_PROGRAM_ID,
    MarketType.METEORA_DAMM_V2: METEORA_DAMM_V2_PROGRAM_ID,
    MarketType.METEORA_DBC: METEORA_DBC_PROGRAM_ID,
    MarketType.RAYDIUM_CPMM: RAYDIUM_CPMM_PROGRAM_ID,
}

_TICK_SRC_TO_MARKET_TYPE: dict[str, MarketType] = {
    "pump": MarketType.PUMP_BONDING_CURVE,
    "curve": MarketType.PUMP_BONDING_CURVE,
    "pool": MarketType.PUMPSWAP_AMM,
    "pump_amm": MarketType.PUMPSWAP_AMM,
    "damm": MarketType.METEORA_DAMM_V2,
}


def _parse_utc_iso(text: str) -> datetime:
    normalized = text.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _ms_to_utc(ms: Any) -> datetime | None:
    if ms is None:
        return None
    try:
        val = float(ms)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return datetime.fromtimestamp(val / 1000.0, tz=UTC)


def _sec_to_utc(sec: Any) -> datetime | None:
    if sec is None:
        return None
    try:
        val = float(sec)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return datetime.fromtimestamp(val, tz=UTC)


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None


def _market_id_for(market_type: MarketType, mint: str, pool_address: str | None) -> str:
    if market_type == MarketType.PUMP_BONDING_CURVE:
        return f"bc:{mint}"
    if market_type == MarketType.PUMPSWAP_AMM:
        return f"pumpswap:{pool_address or mint}"
    return f"{market_type.value.lower()}:{pool_address or mint}"


@dataclass(frozen=True, slots=True)
class LegacyTickRecord:
    """Normalized tick row from `ticks/**/*.csv`."""

    mint: str
    market_id: str
    market_type: MarketType
    src: str
    ts_chain: datetime
    ts_recv: datetime
    availability_ts: datetime | None
    price_usd: Decimal | None
    price_sol: Decimal | None
    liq_sol: Decimal | None
    ingest_mode: IngestMode
    data_quality: DataQualityFlag


@dataclass(frozen=True, slots=True)
class LegacyQuoteRecord:
    """Jupiter executable quote calibration row from `paths/**/quotes.jsonl`."""

    mint: str
    symbol: str | None
    ts_chain: datetime
    age_s: float | None
    sol_usd: Decimal | None
    sol_in: int | None
    tokens: int | None
    buy_impact: Decimal | None
    sol_out: int | None
    sell_impact: Decimal | None
    route: str | None
    ingest_mode: IngestMode = IngestMode.BACKFILL
    availability_ts: datetime | None = None


@dataclass(frozen=True, slots=True)
class LegacyDecisionRecord:
    """Audit-only bot decision row from `paths/**/decisions.jsonl`."""

    kind: str
    bot: str
    strategy: str | None
    mint: str
    symbol: str | None
    ts_chain: datetime | None
    entry_ts: datetime | None
    exit_ts: datetime | None
    result: float | None
    pnl_usd: float | None
    reason: str | None
    raw: dict[str, Any]
    audit_only: bool = True
    excluded_from_outcome_labels: bool = True


@dataclass(slots=True)
class LegacyImportSummary:
    """Aggregated result of importing a daily legacy export archive or directory."""

    source_path: str
    tokens: dict[str, TokenModel] = field(default_factory=dict)
    markets: dict[str, MarketInstanceModel] = field(default_factory=dict)
    swaps: list[SwapEventModel] = field(default_factory=list)
    ticks: list[LegacyTickRecord] = field(default_factory=list)
    quotes: list[LegacyQuoteRecord] = field(default_factory=list)
    decisions: list[LegacyDecisionRecord] = field(default_factory=list)
    skipped_rows: int = 0
    files_processed: int = 0

    def outcome_eligible_decisions(self) -> list[LegacyDecisionRecord]:
        """Return only decisions not excluded by pre-Dec-5 fictional fill guard."""
        return [d for d in self.decisions if not d.excluded_from_outcome_labels]


class LegacyImporter:
    """Importer for `.tar.gz` and unpacked `PUMPFUN_ALPHA_RESEARCH_V2_2` exports."""

    def __init__(self, config: LegacyImportConfig | None = None) -> None:
        self.config = config or LegacyImportConfig()
        self._cutoff_dt = _parse_utc_iso(self.config.fictional_paper_cutoff_utc)

    def import_path(
        self,
        path: Path | str,
        *,
        quote_to_sol_rates: Mapping[str, Decimal] | None = None,
    ) -> LegacyImportSummary:
        """Import either a `.tar.gz` archive (safely extracted) or an unpacked directory."""
        src = Path(path)
        if not src.exists():
            raise FileNotFoundError(f"Legacy export path does not exist: {src}")

        if src.is_dir():
            return self._import_directory(src, source_label=str(src), quote_to_sol_rates=quote_to_sol_rates)

        # Safe extraction into an empty isolated temp dir using tarfile filter="data"
        self.config.unpack_root_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix="legacy_unpack_", dir=str(self.config.unpack_root_dir)))
        try:
            with tarfile.open(src, mode="r:gz") as tf:
                tf.extractall(path=tmp_dir, filter="data")
            return self._import_directory(
                tmp_dir,
                source_label=str(src),
                quote_to_sol_rates=quote_to_sol_rates,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _import_directory(
        self,
        root: Path,
        *,
        source_label: str,
        quote_to_sol_rates: Mapping[str, Decimal] | None = None,
    ) -> LegacyImportSummary:
        summary = LegacyImportSummary(source_path=source_label)
        import_ts = datetime.now(UTC)
        seen_swap_keys: set[str] = set()

        for subdir_name in ("migrations", "migrations_late"):
            base = root / subdir_name
            if not base.exists():
                continue
            for gz_file in sorted(base.rglob("*.json.gz")):
                summary.files_processed += 1
                self._parse_migration_file(
                    gz_file,
                    summary=summary,
                    import_ts=import_ts,
                    seen_swap_keys=seen_swap_keys,
                    source_tag=subdir_name,
                    quote_to_sol_rates=quote_to_sol_rates,
                )

        ticks_root = root / "ticks"
        if ticks_root.exists():
            for csv_file in sorted(ticks_root.rglob("*.csv")):
                summary.files_processed += 1
                self._parse_tick_file(csv_file, summary=summary, import_ts=import_ts)

        paths_root = root / "paths"
        if paths_root.exists():
            for quotes_file in sorted(paths_root.rglob("quotes.jsonl")):
                summary.files_processed += 1
                self._parse_quotes_file(quotes_file, summary=summary)
            for dec_file in sorted(paths_root.rglob("decisions.jsonl")):
                summary.files_processed += 1
                self._parse_decisions_file(dec_file, summary=summary)

        return summary

    def _parse_migration_file(
        self,
        gz_file: Path,
        *,
        summary: LegacyImportSummary,
        import_ts: datetime,
        seen_swap_keys: set[str],
        source_tag: str,
        quote_to_sol_rates: Mapping[str, Decimal] | None,
    ) -> None:
        with gzip.open(gz_file, "rt", encoding="utf-8") as fh:
            doc = json.load(fh)
        if not isinstance(doc, dict):
            return

        meta = doc.get("meta") or {}
        mint = str(meta.get("mint") or gz_file.name.replace(".json.gz", ""))
        if not mint:
            return

        created_chain = _ms_to_utc(meta.get("created_timestamp"))
        grad_chain = _ms_to_utc(meta.get("graduated_timestamp"))
        first_seen = created_chain or grad_chain or import_ts

        if mint not in summary.tokens:
            summary.tokens[mint] = TokenModel(
                mint=mint,
                creator=meta.get("creator"),
                name=meta.get("name"),
                symbol=meta.get("symbol"),
                decimals=6,
                created_at_chain=created_chain,
                first_seen_recv=first_seen,
                current_market_state=MarketState.GRADUATED if grad_chain else MarketState.UNKNOWN,
            )

        trades = doc.get("trades") or []
        for idx, tr in enumerate(trades):
            if not isinstance(tr, dict):
                summary.skipped_rows += 1
                continue
            venue_str = str(tr.get("venue") or "").lower()
            market_type = _VENUE_TO_MARKET_TYPE.get(venue_str, MarketType.EXTERNAL_UNKNOWN)
            pool_addr = tr.get("pool") or (
                meta.get("pump_swap_pool") if market_type == MarketType.PUMPSWAP_AMM else None
            )
            if not pool_addr and market_type == MarketType.PUMP_BONDING_CURVE:
                pool_addr = f"bc:{mint}"
            pool_addr_str = str(pool_addr or meta.get("pool_address") or mint)
            market_id = _market_id_for(market_type, mint, pool_addr_str)

            quote_mint = str(tr.get("quote_mint") or WSOL_MINT)
            raw_qdec = tr.get("quote_dec")
            raw_bdec = tr.get("base_dec")
            quote_dec = int(str(raw_qdec)) if raw_qdec is not None else 9
            base_dec = int(str(raw_bdec)) if raw_bdec is not None else 6
            trade_ts = _ms_to_utc(tr.get("ts"))

            if market_id not in summary.markets:
                summary.markets[market_id] = MarketInstanceModel(
                    market_id=market_id,
                    mint=mint,
                    market_type=market_type,
                    pool_address=pool_addr_str if market_type != MarketType.PUMP_BONDING_CURVE else None,
                    base_mint=mint,
                    quote_mint=quote_mint,
                    start_time=trade_ts or grad_chain or first_seen,
                    status="MIGRATED"
                    if market_type == MarketType.PUMP_BONDING_CURVE and grad_chain
                    else "ACTIVE",
                    is_verified_pool=(
                        market_type in (MarketType.PUMP_BONDING_CURVE, MarketType.PUMPSWAP_AMM)
                    ),
                )

            side_raw = str(tr.get("side") or "").upper()
            if side_raw not in ("BUY", "SELL"):
                summary.skipped_rows += 1
                continue

            try:
                base_raw = int(tr["base"])
                quote_raw = int(tr["quote"])
            except (KeyError, TypeError, ValueError):
                summary.skipped_rows += 1
                continue

            if base_raw < 0 or quote_raw < 0:
                summary.skipped_rows += 1
                continue

            quote_ui = Decimal(quote_raw) / (Decimal(10) ** quote_dec)
            token_ui = Decimal(base_raw) / (Decimal(10) ** base_dec)
            price = (quote_ui / token_ui) if token_ui > 0 else Decimal("0")

            is_sol_quote = quote_mint in SOL_QUOTE_MINTS
            if is_sol_quote:
                sol_equiv: Decimal | None = quote_ui
                price_in_sol: Decimal | None = price
                quality = DataQualityFlag.BACKFILL_API_PUMPFUN
            else:
                rate = quote_to_sol_rates.get(quote_mint) if quote_to_sol_rates else None
                if rate is not None and rate > 0:
                    sol_equiv = quote_ui * rate
                    price_in_sol = price * rate
                else:
                    sol_equiv = None
                    price_in_sol = None
                quality = DataQualityFlag.NON_WSOL_QUOTE

            sig = str(tr.get("tx") or f"legacy:{mint}:{idx}")
            key = CanonicalEventKey.build(
                signature=sig,
                instruction_index=None,
                inner_instruction_index=None,
                event_index=None,
                first_seen_at=import_ts,
                first_provider="legacy_export",
                surrogate_hint=f"{source_tag}:{market_id}:{tr.get('ts')}:{side_raw}:{base_raw}:{quote_raw}",
            )
            if key.event_key in seen_swap_keys:
                continue
            seen_swap_keys.add(key.event_key)

            summary.swaps.append(
                SwapEventModel(
                    signature=sig,
                    event_key=key.event_key,
                    mint=mint,
                    market_id=market_id,
                    market_type=market_type,
                    pool_address=pool_addr_str,
                    program_id=_VENUE_TO_PROGRAM_ID.get(market_type, "UNKNOWN_PROGRAM"),
                    instruction_type=f"LEGACY_{venue_str.upper() or 'SWAP'}",
                    side=SwapSide(side_raw),
                    quote_mint=quote_mint,
                    quote_decimals=quote_dec,
                    token_decimals=base_dec,
                    quote_amount_raw=quote_raw,
                    quote_amount_ui=quote_ui,
                    token_amount_raw=base_raw,
                    token_amount_ui=token_ui,
                    sol_equivalent_ui=sol_equiv,
                    price=price,
                    price_in_sol=price_in_sol,
                    trader=None,
                    trader_api=str(tr["trader"]) if tr.get("trader") else None,
                    ts_chain=trade_ts,
                    ts_recv=import_ts,
                    availability_ts=None,
                    slot=None,
                    decoder_version=DECODER_VERSION,
                    commitment=CommitmentLevel.CONFIRMED,
                    ingest_mode=IngestMode.BACKFILL,
                    data_quality=quality,
                )
            )

    def _parse_tick_file(
        self,
        csv_file: Path,
        *,
        summary: LegacyImportSummary,
        import_ts: datetime,
    ) -> None:
        mint = csv_file.stem
        with csv_file.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                ts_chain = _ms_to_utc(row.get("ts_ms"))
                if ts_chain is None:
                    summary.skipped_rows += 1
                    continue
                src = str(row.get("src") or "").strip().lower()
                market_type = _TICK_SRC_TO_MARKET_TYPE.get(src, MarketType.EXTERNAL_UNKNOWN)
                market_id = _market_id_for(market_type, mint, None)

                if market_id not in summary.markets:
                    summary.markets[market_id] = MarketInstanceModel(
                        market_id=market_id,
                        mint=mint,
                        market_type=market_type,
                        pool_address=None,
                        base_mint=mint,
                        quote_mint=WSOL_MINT,
                        start_time=ts_chain,
                        status="ACTIVE",
                        is_verified_pool=(
                            market_type in (MarketType.PUMP_BONDING_CURVE, MarketType.PUMPSWAP_AMM)
                        ),
                    )

                summary.ticks.append(
                    LegacyTickRecord(
                        mint=mint,
                        market_id=market_id,
                        market_type=market_type,
                        src=src,
                        ts_chain=ts_chain,
                        ts_recv=import_ts,
                        availability_ts=None,
                        price_usd=_to_decimal(row.get("price_usd")),
                        price_sol=_to_decimal(row.get("price_sol")),
                        liq_sol=_to_decimal(row.get("liq_sol")),
                        ingest_mode=IngestMode.BACKFILL,
                        data_quality=DataQualityFlag.BACKFILL_PRICE_STREAM,
                    )
                )

    def _parse_quotes_file(
        self,
        quotes_file: Path,
        *,
        summary: LegacyImportSummary,
    ) -> None:
        with quotes_file.open("r", encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError:
                    summary.skipped_rows += 1
                    continue
                ts_chain = _sec_to_utc(row.get("ts"))
                mint = row.get("mint")
                if ts_chain is None or not mint:
                    summary.skipped_rows += 1
                    continue
                summary.quotes.append(
                    LegacyQuoteRecord(
                        mint=str(mint),
                        symbol=str(row["symbol"]) if row.get("symbol") else None,
                        ts_chain=ts_chain,
                        age_s=float(row["age_s"]) if row.get("age_s") is not None else None,
                        sol_usd=_to_decimal(row.get("sol_usd")),
                        sol_in=int(row["sol_in"]) if row.get("sol_in") is not None else None,
                        tokens=int(row["tokens"]) if row.get("tokens") is not None else None,
                        buy_impact=_to_decimal(row.get("buy_impact")),
                        sol_out=int(row["sol_out"]) if row.get("sol_out") is not None else None,
                        sell_impact=_to_decimal(row.get("sell_impact")),
                        route=str(row["route"]) if row.get("route") else None,
                    )
                )

    def _parse_decisions_file(
        self,
        dec_file: Path,
        *,
        summary: LegacyImportSummary,
    ) -> None:
        with dec_file.open("r", encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError:
                    summary.skipped_rows += 1
                    continue
                mint = row.get("mint")
                if not mint:
                    summary.skipped_rows += 1
                    continue
                ts_chain = _sec_to_utc(row.get("ts"))
                entry_ts = _sec_to_utc(row.get("entry_ts"))
                exit_ts = _sec_to_utc(row.get("exit_ts"))

                ref_ts = exit_ts or entry_ts or ts_chain
                is_pre_dec5 = ref_ts is None or ref_ts < self._cutoff_dt
                excluded = self.config.exclude_pre_dec5_fictional_fills and is_pre_dec5

                summary.decisions.append(
                    LegacyDecisionRecord(
                        kind=str(row.get("kind") or "unknown"),
                        bot=str(row.get("bot") or "unknown"),
                        strategy=str(row["strategy"]) if row.get("strategy") else None,
                        mint=str(mint),
                        symbol=str(row["symbol"]) if row.get("symbol") else None,
                        ts_chain=ts_chain,
                        entry_ts=entry_ts,
                        exit_ts=exit_ts,
                        result=float(row["result"]) if row.get("result") is not None else None,
                        pnl_usd=float(row["pnl_usd"]) if row.get("pnl_usd") is not None else None,
                        reason=str(row["reason"]) if row.get("reason") else None,
                        raw=row,
                        audit_only=True,
                        excluded_from_outcome_labels=excluded,
                    )
                )


def export_legacy_summary_to_parquet(summary: LegacyImportSummary, parquet_dir: Path) -> dict[str, str]:
    """Write imported BACKFILL records to Parquet tables consumable by `run_research.py`."""
    import polars as pl

    parquet_dir.mkdir(parents=True, exist_ok=True)
    swap_rows: list[dict[str, Any]] = []
    for s in summary.swaps:
        eff_price = float(s.price_in_sol) if s.price_in_sol is not None else float(s.price)
        swap_rows.append(
            {
                "mint": s.mint,
                "market_id": s.market_id,
                "market_type": s.market_type.value,
                "price": eff_price,
                "sol_equivalent_ui": float(s.sol_equivalent_ui) if s.sol_equivalent_ui is not None else None,
                "side": s.side.value,
                "trader": s.trader,
                "trader_api": s.trader_api,
                "lp_fee_bps": s.lp_fee_bps,
                "protocol_fee_bps": s.protocol_fee_bps,
                "ts_chain": s.ts_chain,
                "ts_recv": s.ts_recv,
                "availability_ts": None,
                "slot": s.slot,
                "ingest_mode": IngestMode.BACKFILL.value,
                "data_quality": s.data_quality.value,
            }
        )

    reserve_rows: list[dict[str, Any]] = []
    for t in summary.ticks:
        liq_lamports = int(float(t.liq_sol) * 1e9) if t.liq_sol is not None else None
        reserve_rows.append(
            {
                "mint": t.mint,
                "market_id": t.market_id,
                "market_type": t.market_type.value,
                "ts_chain": t.ts_chain,
                "ts_recv": t.ts_recv,
                "availability_ts": None,
                "virtual_sol_reserves": liq_lamports,
                "real_sol_reserves": liq_lamports,
                "bonding_curve_progress_pct": (
                    100.0 if t.market_type == MarketType.PUMPSWAP_AMM else None
                ),
                "is_non_standard_curve": False,
            }
        )

    token_rows: list[dict[str, Any]] = [
        {
            "mint": tok.mint,
            "created_at_chain": tok.created_at_chain,
            "first_seen_recv": tok.first_seen_recv,
            "current_market_state": tok.current_market_state.value,
            "is_non_standard_curve": tok.is_non_standard_curve,
        }
        for tok in summary.tokens.values()
    ]

    out_paths: dict[str, str] = {}
    swaps_fp = parquet_dir / "swaps.parquet"
    pl.DataFrame(swap_rows, infer_schema_length=None).write_parquet(swaps_fp)
    out_paths["swaps"] = str(swaps_fp)

    if reserve_rows:
        res_fp = parquet_dir / "reserves.parquet"
        pl.DataFrame(reserve_rows, infer_schema_length=None).write_parquet(res_fp)
        out_paths["reserves"] = str(res_fp)

    if token_rows:
        tok_fp = parquet_dir / "tokens.parquet"
        pl.DataFrame(token_rows, infer_schema_length=None).write_parquet(tok_fp)
        out_paths["tokens"] = str(tok_fp)

    return out_paths


def import_legacy_exports(
    *,
    path: Path | str | None = None,
    parquet_out: Path | None = None,
    index_url: str | None = None,
    unpack_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """CLI entrypoint helper for `main.py import-legacy`."""
    cfg = LegacyImportConfig()
    if unpack_dir is not None:
        cfg.unpack_root_dir = unpack_dir
    importer = LegacyImporter(cfg)

    if path is not None:
        if dry_run:
            return {"dry_run": True, "path": str(path), "exists": Path(path).exists()}
        summary = importer.import_path(path)
        parquet_files = (
            export_legacy_summary_to_parquet(summary, parquet_out) if parquet_out is not None else {}
        )
        return {
            "source_path": summary.source_path,
            "files_processed": summary.files_processed,
            "tokens_count": len(summary.tokens),
            "markets_count": len(summary.markets),
            "swaps_count": len(summary.swaps),
            "ticks_count": len(summary.ticks),
            "quotes_count": len(summary.quotes),
            "decisions_audit_only_count": len(summary.decisions),
            "decisions_outcome_eligible_count": len(summary.outcome_eligible_decisions()),
            "skipped_rows": summary.skipped_rows,
            "parquet_files": parquet_files,
        }

    return {
        "dry_run": dry_run,
        "index_url": index_url or cfg.export_index_url,
        "unpack_dir": str(cfg.unpack_root_dir),
        "note": "Pass --path <archive.tar.gz or directory> to import local export archives.",
    }

