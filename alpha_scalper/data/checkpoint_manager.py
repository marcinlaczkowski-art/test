"""Atomic stream checkpointing and gap detection (Section 6.3)."""

from __future__ import annotations

import inspect
import json
import logging
import os
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from data.models import CollectorSessionModel, CoverageGapModel, ensure_utc

if not CoverageGapModel.__pydantic_complete__:
    CoverageGapModel.model_rebuild(_types_namespace={"Literal": Literal})

logger = logging.getLogger(__name__)


class CheckpointManager:
    """Tracks per-provider slot/signature checkpoints and emits `GAP_DETECTED` records."""

    def __init__(
        self,
        checkpoint_path: Path | str,
        *,
        session_id: str | None = None,
        coverage_repo: Any | None = None,
        redis_cache: Any | None = None,
        on_gap_detected: Callable[[CoverageGapModel], Any] | None = None,
    ) -> None:
        self.checkpoint_path = Path(checkpoint_path)
        self.session_id = session_id or f"sess-{uuid.uuid4().hex[:12]}"
        self.coverage_repo = coverage_repo
        self.redis_cache = redis_cache
        self.on_gap_detected = on_gap_detected

        self._lock = threading.RLock()
        self._providers: dict[str, dict[str, Any]] = {}
        self._gaps: list[CoverageGapModel] = []

        self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not self.checkpoint_path.exists():
            return
        try:
            data = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load checkpoint file %s: %s", self.checkpoint_path, exc)
            return
        if not isinstance(data, dict):
            return
        providers = data.get("providers")
        if isinstance(providers, dict):
            for provider, state in providers.items():
                if isinstance(provider, str) and isinstance(state, dict):
                    self._providers[provider] = dict(state)

    def _save_atomic(self) -> None:
        payload = {
            "session_id": self.session_id,
            "updated_at": datetime.now(UTC).isoformat(),
            "providers": self._providers,
        }
        tmp_path = self.checkpoint_path.with_name(f"{self.checkpoint_path.name}.tmp")
        serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, self.checkpoint_path)

    def _ensure_provider(self, provider: str, now_utc: datetime) -> dict[str, Any]:
        if provider not in self._providers:
            self._providers[provider] = {
                "session_id": self.session_id,
                "provider": provider,
                "started_at": now_utc.isoformat(),
                "ended_at": None,
                "last_slot": None,
                "last_signature": None,
                "last_event_ts": None,
                "status": "RUNNING",
                "disconnected": False,
                "disconnected_at_slot": None,
                "received_events": 0,
                "persisted_events": 0,
                "recovered_events": 0,
                "dropped_events": 0,
            }
        return self._providers[provider]

    def _record_gap(self, gap: CoverageGapModel) -> CoverageGapModel:
        self._gaps.append(gap)
        if self.on_gap_detected is not None:
            self.on_gap_detected(gap)
        return gap

    @property
    def gaps(self) -> list[CoverageGapModel]:
        with self._lock:
            return list(self._gaps)

    def observe_slot(
        self,
        provider: str,
        slot: int,
        signature: str | None = None,
        ts_recv: datetime | None = None,
        expected_max_slot_jump: int = 1,
        *,
        continuous_stream: bool = True,
    ) -> CoverageGapModel | None:
        """Advance provider checkpoint and emit `CoverageGapModel` on reconnect or slot jump."""
        if slot < 0:
            raise ValueError("slot must be >= 0")
        if expected_max_slot_jump < 0:
            raise ValueError("expected_max_slot_jump must be >= 0")
        now_utc = ensure_utc(ts_recv) if ts_recv is not None else datetime.now(UTC)
        assert now_utc is not None

        emitted_gap: CoverageGapModel | None = None
        with self._lock:
            state = self._ensure_provider(provider, now_utc)
            prev_slot: int | None = state.get("last_slot")
            was_disconnected = bool(state.get("disconnected", False))

            if was_disconnected and prev_slot is not None and slot > prev_slot + 1:
                emitted_gap = CoverageGapModel(
                    gap_id=f"gap-{provider}-{prev_slot + 1}-{slot - 1}-{uuid.uuid4().hex[:8]}",
                    provider=provider,
                    start_slot=prev_slot + 1,
                    end_slot=slot - 1,
                    detected_at=now_utc,
                    recovery_status="GAP_DETECTED",
                    details={
                        "reason": "reconnect_slot_gap",
                        "last_slot_before": prev_slot,
                        "resumed_slot": slot,
                    },
                )
            elif (
                continuous_stream
                and prev_slot is not None
                and slot > prev_slot + expected_max_slot_jump
            ):
                emitted_gap = CoverageGapModel(
                    gap_id=f"gap-{provider}-{prev_slot + 1}-{slot - 1}-{uuid.uuid4().hex[:8]}",
                    provider=provider,
                    start_slot=prev_slot + 1,
                    end_slot=slot - 1,
                    detected_at=now_utc,
                    recovery_status="GAP_DETECTED",
                    details={
                        "reason": "unexpected_slot_jump",
                        "last_slot": prev_slot,
                        "observed_slot": slot,
                        "expected_max_slot_jump": expected_max_slot_jump,
                    },
                )

            state["disconnected"] = False
            state["disconnected_at_slot"] = None
            state["status"] = "RUNNING"
            if prev_slot is None or slot >= prev_slot:
                state["last_slot"] = slot
                if signature is not None:
                    state["last_signature"] = signature
            state["last_event_ts"] = now_utc.isoformat()
            state["received_events"] = int(state.get("received_events", 0)) + 1
            self._save_atomic()

            if emitted_gap is not None:
                self._record_gap(emitted_gap)
            return emitted_gap

    def on_disconnect(
        self,
        provider: str,
        *,
        ts: datetime | None = None,
    ) -> None:
        """Mark provider disconnected so the subsequent resume detects any slot gap."""
        now_utc = ensure_utc(ts) if ts is not None else datetime.now(UTC)
        assert now_utc is not None
        with self._lock:
            state = self._ensure_provider(provider, now_utc)
            state["disconnected"] = True
            state["disconnected_at_slot"] = state.get("last_slot")
            state["status"] = "DISCONNECTED"
            self._save_atomic()

    def on_reconnect(
        self,
        provider: str,
        resumed_slot: int | None = None,
        *,
        ts: datetime | None = None,
    ) -> CoverageGapModel | None:
        """Handle explicit provider reconnect and emit `GAP_DETECTED` if slots were missed."""
        now_utc = ensure_utc(ts) if ts is not None else datetime.now(UTC)
        assert now_utc is not None
        emitted_gap: CoverageGapModel | None = None

        with self._lock:
            state = self._ensure_provider(provider, now_utc)
            prev_slot: int | None = state.get("last_slot")
            was_disconnected = bool(state.get("disconnected", False))

            if resumed_slot is not None and prev_slot is not None and resumed_slot > prev_slot + 1:
                emitted_gap = CoverageGapModel(
                    gap_id=f"gap-{provider}-{prev_slot + 1}-{resumed_slot - 1}-{uuid.uuid4().hex[:8]}",
                    provider=provider,
                    start_slot=prev_slot + 1,
                    end_slot=resumed_slot - 1,
                    detected_at=now_utc,
                    recovery_status="GAP_DETECTED",
                    details={
                        "reason": "explicit_reconnect_gap",
                        "last_slot_before": prev_slot,
                        "resumed_slot": resumed_slot,
                    },
                )
            elif resumed_slot is None and was_disconnected and prev_slot is not None:
                emitted_gap = CoverageGapModel(
                    gap_id=f"gap-{provider}-{prev_slot + 1}-open-{uuid.uuid4().hex[:8]}",
                    provider=provider,
                    start_slot=prev_slot + 1,
                    end_slot=None,
                    detected_at=now_utc,
                    recovery_status="GAP_DETECTED",
                    details={
                        "reason": "explicit_reconnect_unknown_end_slot",
                        "last_slot_before": prev_slot,
                    },
                )

            state["disconnected"] = False
            state["disconnected_at_slot"] = None
            state["status"] = "RUNNING"
            if resumed_slot is not None and (prev_slot is None or resumed_slot >= prev_slot):
                state["last_slot"] = resumed_slot
                state["last_event_ts"] = now_utc.isoformat()
            self._save_atomic()

            if emitted_gap is not None:
                self._record_gap(emitted_gap)
            return emitted_gap

    def increment_counters(
        self,
        provider: str,
        *,
        persisted: int = 0,
        recovered: int = 0,
        dropped: int = 0,
    ) -> None:
        now_utc = datetime.now(UTC)
        with self._lock:
            state = self._ensure_provider(provider, now_utc)
            state["persisted_events"] = int(state.get("persisted_events", 0)) + persisted
            state["recovered_events"] = int(state.get("recovered_events", 0)) + recovered
            state["dropped_events"] = int(state.get("dropped_events", 0)) + dropped
            self._save_atomic()

    def get_session(self, provider: str) -> CollectorSessionModel | None:
        """Return current `CollectorSessionModel` for `provider` if tracked."""
        with self._lock:
            state = self._providers.get(provider)
            if state is None:
                return None
            started_raw = state.get("started_at")
            ended_raw = state.get("ended_at")
            last_ev_raw = state.get("last_event_ts")
            return CollectorSessionModel(
                session_id=str(state.get("session_id") or self.session_id),
                provider=provider,
                started_at=datetime.fromisoformat(started_raw)
                if isinstance(started_raw, str)
                else datetime.now(UTC),
                ended_at=datetime.fromisoformat(ended_raw) if isinstance(ended_raw, str) else None,
                last_slot=state.get("last_slot"),
                last_signature=state.get("last_signature"),
                last_event_ts=datetime.fromisoformat(last_ev_raw)
                if isinstance(last_ev_raw, str)
                else None,
                status=str(state.get("status") or "RUNNING"),
                received_events=int(state.get("received_events", 0)),
                persisted_events=int(state.get("persisted_events", 0)),
                recovered_events=int(state.get("recovered_events", 0)),
                dropped_events=int(state.get("dropped_events", 0)),
            )

    def get_checkpoint(self, provider: str) -> dict[str, Any] | None:
        with self._lock:
            state = self._providers.get(provider)
            return dict(state) if state is not None else None

    async def _maybe_await(self, res: Any) -> Any:
        if inspect.isawaitable(res):
            return await res
        return res

    async def sync_external(self, provider: str | None = None) -> None:
        """Sync session checkpoints and gaps to optional `CoverageRepository` and `RedisCache`."""
        providers = [provider] if provider is not None else list(self._providers.keys())
        for prov in providers:
            session = self.get_session(prov)
            if session is None:
                continue
            if self.coverage_repo is not None:
                for method_name in ("upsert_session", "save_session", "update_session"):
                    fn = getattr(self.coverage_repo, method_name, None)
                    if callable(fn):
                        await self._maybe_await(fn(session))
                        break
            if self.redis_cache is not None:
                payload = session.model_dump(mode="json")
                key = f"checkpoint:{prov}"
                if callable(getattr(self.redis_cache, "set_checkpoint", None)):
                    await self._maybe_await(self.redis_cache.set_checkpoint(prov, payload))
                elif callable(getattr(self.redis_cache, "set_json", None)):
                    await self._maybe_await(self.redis_cache.set_json(key, payload))
                elif callable(getattr(self.redis_cache, "set", None)):
                    await self._maybe_await(self.redis_cache.set(key, json.dumps(payload)))

        if self.coverage_repo is not None and self._gaps:
            for gap in self._gaps:
                if provider is not None and gap.provider != provider:
                    continue
                for method_name in ("record_gap", "upsert_gap", "save_gap"):
                    fn = getattr(self.coverage_repo, method_name, None)
                    if callable(fn):
                        await self._maybe_await(fn(gap))
                        break
