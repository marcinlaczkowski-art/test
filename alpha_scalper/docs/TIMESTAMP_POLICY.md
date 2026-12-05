# ALPHA SCALPER V2.1 — Timestamp & Anti-Look-Ahead Policy

Zero-look-ahead integrity is enforced at the model validation layer (`alpha_scalper/data/models.py` -> `TimestampEnvelope`) and database schema layer. Every event carries explicit provenance distinguishing **when it happened on Solana**, **when a provider published it**, **when our collector received it**, and **when it became available for causal inference**.

---

## 1. The 17 Core Fields of `TimestampEnvelope`

`TimestampEnvelope` (`extra="forbid"`) separates ordering coordinates, pipeline timestamps, clock/host provenance, and quality metadata:

| # | Field | Type | Required | Stage 0 Policy |
| --- | --- | --- | --- | --- |
| 1 | `slot` | `int \| None` (`>= 0`) | Optional | Solana slot number; `None` if source omits slot |
| 2 | `tx_index` | `int \| None` (`>= 0`) | Optional | Transaction position within block |
| 3 | `instruction_index` | `int \| None` (`>= 0`) | Optional | Top-level instruction index |
| 4 | `inner_instruction_index` | `int \| None` (`>= 0`) | Optional | CPI / inner instruction index |
| 5 | `event_index` | `int \| None` (`>= 0`) | Optional | Event index emitted inside instruction logs |
| 6 | `ts_chain` | `datetime \| None` (UTC) | Optional | Solana block timestamp (`blockTime`); `None` if unknown — never guessed |
| 7 | `ts_published` | `datetime \| None` (UTC) | Optional | Upstream provider publish time; `None` if provider omits it |
| 8 | `ts_recv` | `datetime` (UTC) | **Required** | Wall-clock UTC time collector received message |
| 9 | `ts_indicator` | `datetime \| None` (UTC) | Optional | UTC time feature/indicator computation completed |
| 10 | `ts_signal` | `datetime \| None` (UTC) | Optional | UTC time research hypothesis/signal evaluated |
| 11 | `ts_exec_submit` | `datetime \| None` (UTC) | **Must be `None`** | Forbidden in Stage 0 (reserved for Stage 1+) |
| 12 | `ts_exec_landed` | `datetime \| None` (UTC) | **Must be `None`** | Forbidden in Stage 0 (reserved for Stage 1+) |
| 13 | `ts_exec_finalized` | `datetime \| None` (UTC) | **Must be `None`** | Forbidden in Stage 0 (reserved for Stage 1+) |
| 14 | `process_monotonic_ns` | `int` (`>= 0`) | **Required** | `time.monotonic_ns()` for intra-process ordering immune to NTP jumps |
| 15 | `collector_instance_id` | `str` | **Required** | Instance identifier (e.g., `alpha-collector-01`) |
| 16 | `boot_id` | `str` | **Required** | Process/container boot UUID distinguishing restarts |
| 17 | `availability_ts` | `datetime \| None` (UTC) | Mode-dependent | **Must be `None`** for `BACKFILL`; defaults to `ts_recv` for `LIVE` |

*(Plus provenance enums on the envelope: `ingest_mode` (`LIVE | BACKFILL | MOCK`), `commitment` (`processed | confirmed | finalized`), `data_quality` (`DataQualityFlag`), and `ts_chain_source`.)*

---

## 2. Hard Invariants Enforced in Code

### 2.1 Strict UTC-Only Datetimes (`ensure_utc`)

- Every `datetime` field passes through `ensure_utc()`.
- Naive datetimes (`tzinfo is None` or `utcoffset is None`) raise `ValueError("Naive datetime is forbidden by TIMESTAMP_POLICY: ...")`.
- Non-UTC aware datetimes are normalized to `timezone.utc`.
- PostgreSQL (`TZ=UTC`, `PGTZ=UTC`) and Docker containers (`TZ=UTC`) operate exclusively in UTC.

### 2.2 Unknown Timestamps Stay `None` (No Clamping or Substitution)

- Legacy V2.1 contained `min(acquired_at_ms, signal_ts_ms)` clamping bugs that fabricated causal availability.
- In V2.1 Stage 0, if `ts_chain` or `ts_published` is not provided by the feed, it **must remain `None`**.
- Never copy `ts_recv` into `ts_chain`, and never copy `ts_chain` into `availability_ts`.

### 2.3 Strict `LIVE` vs `BACKFILL` Separation

Enforced by `TimestampEnvelope._enforce_timestamp_policy`, `ChainEventModel._check_backfill_availability`, `SwapEventModel._check_backfill`, and `TimestampConfig._forbid_synthetic_availability`:

1. **`ingest_mode == IngestMode.LIVE`:**
   - Represents real-time observation by the running collector.
   - If `availability_ts` is `None`, it is automatically populated as `availability_ts = ts_recv`.
2. **`ingest_mode == IngestMode.BACKFILL`:**
   - Represents historical recovery (`getTransaction`, daily `.tar.gz` exports, legacy imports).
   - `availability_ts` **must be `None`**. Supplying any non-`None` `availability_ts` raises `ValueError("Section 3.1 / 6.5 / 8 violation: BACKFILL events must have availability_ts=None ...")`.
   - Reason: historical trades recovered hours or days later were **not** proven observable at `ts_chain` in real time.

### 2.4 Stage 0 Execution Timestamp Lock

Setting any of `ts_exec_submit`, `ts_exec_landed`, or `ts_exec_finalized` raises `ValueError("Stage 0 forbids populating ts_exec_* fields.")`.

---

## 3. Zero-Look-Ahead Research Rule

When reconstructing features or evaluating a decision at causal evaluation timestamp `T`:

1. **Strict filter:** `availability_ts IS NOT NULL AND availability_ts <= T`.
2. **Consequence:** `BACKFILL` rows (`availability_ts IS NULL`) can be used for **ground-truth outcome labeling** (what actually happened to price/reserves after `T`), **market structure / trap discovery**, and **cohort completeness checks**, **never** as proof of real-time live feature availability at `T`.
3. **Intra-slot ordering:** When multiple `LIVE` events share the same `slot` or second, sort deterministically by `(slot, tx_index, instruction_index, inner_instruction_index, event_index, process_monotonic_ns)`.
