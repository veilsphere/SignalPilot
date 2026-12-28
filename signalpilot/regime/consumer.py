"""Market regime ingestion with expiry validation."""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class RegimeState(StrEnum):
    normal = "NORMAL"
    caution = "CAUTION"
    high_risk = "HIGH_RISK"
    crisis = "CRISIS"
    unknown = "UNKNOWN"


class MarketRegimeConsumer:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._cached = storage.load_market_regime(conn)

    def ingest(self, payload: dict[str, Any]) -> RegimeState:
        state_raw = str(payload.get("state") or payload.get("regime") or "UNKNOWN").upper()
        try:
            state = RegimeState(state_raw)
        except ValueError:
            state = RegimeState.unknown
        expires = payload.get("expires_at") or payload.get("expiresAt")
        received = datetime.now(UTC).isoformat()
        regime = storage.PersistedRegime(
            state=state.value,
            source=str(payload.get("source")) if payload.get("source") else None,
            revision=int(payload["revision"]) if payload.get("revision") is not None else None,
            confidence=float(payload["confidence"])
            if payload.get("confidence") is not None
            else None,
            expires_at=str(expires) if expires else None,
            received_at=received,
            label_v1=_optional_text(payload.get("label_v1")),
            macro_state=_optional_text(payload.get("macro_state")),
            breadth_state=_optional_text(payload.get("breadth_state")),
            highvol_dir=_optional_text(payload.get("highvol_dir")),
            candle_close_time=_optional_text(payload.get("candle_close_time")),
            as_of=_optional_text(payload.get("as_of")),
        )
        previous = self._cached.state if self._cached is not None else None
        storage.save_market_regime(self.conn, regime)
        self._cached = regime
        if previous != state.value:
            storage.append_state_transition(
                self.conn,
                entity_type="regime",
                entity_id="global",
                from_state=previous,
                to_state=state.value,
                detail=regime.source,
            )
            from signalpilot.operator_audit import append_operator_audit

            append_operator_audit(
                self.conn,
                action="regime_change",
                category="system",
                actor="system",
                source=regime.source or "regime",
                detail=f"{previous or '—'} → {state.value}",
            )
        return state

    def effective_state(self, *, now: datetime | None = None) -> RegimeState:
        current = storage.load_market_regime(self.conn)
        if current.expires_at:
            ts = datetime.fromisoformat(current.expires_at.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if (now or datetime.now(UTC)) >= ts:
                return RegimeState.unknown
        try:
            return RegimeState(current.state)
        except ValueError:
            return RegimeState.unknown

    def allows_new_entries(self) -> bool:
        if self._cached.source == "stablecoin_depeg":
            return False
        state = self.effective_state()
        if state in (RegimeState.normal, RegimeState.caution):
            return True
        current = storage.load_market_regime(self.conn)
        # Optional feed: a seed/missing UNKNOWN must not block entries.
        # Expired or ingested crisis/high-risk labels still block.
        return current.state == RegimeState.unknown and not current.source

    def ingest_depeg_alert(self, payload: dict[str, Any]) -> bool:
        """Record depeg alert without auto-liquidating (master prompt: unverified alert)."""
        self.ingest(
            {
                "state": "HIGH_RISK",
                "source": "stablecoin_depeg",
                "expires_at": payload.get("expires_at"),
                "confidence": payload.get("confidence"),
            }
        )
        return not self.allows_new_entries()
