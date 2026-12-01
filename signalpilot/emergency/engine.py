"""Emergency levels L1–L3 with persistent, idempotent state."""

from __future__ import annotations

import logging
import sqlite3
from enum import IntEnum
from typing import Any

from signalpilot.emergency.actions import cancel_pending_entry_orders, execute_authorized_reduction
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


class EmergencyLevel(IntEnum):
    none = 0
    level_1 = 1
    level_2 = 2
    level_3 = 3


class EmergencyEngine:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        persisted = storage.load_emergency(conn)
        self.level = EmergencyLevel(persisted.level)
        self.reason = persisted.reason
        self.detail = persisted.detail

    def _persist(self) -> None:
        storage.save_emergency(
            self.conn,
            storage.PersistedEmergency(
                level=int(self.level),
                reason=self.reason,
                detail=self.detail,
            ),
        )
        storage.append_state_transition(
            self.conn,
            entity_type="emergency",
            entity_id="global",
            from_state=None,
            to_state=f"L{int(self.level)}",
            detail=self.reason,
        )

    def trigger(
        self,
        level: EmergencyLevel,
        *,
        reason: str,
        detail: str | None = None,
        trigger_key: str | None = None,
    ) -> bool:
        key = trigger_key or f"{reason}:{int(level)}"
        if not storage.record_emergency_trigger(
            self.conn, trigger_key=key, level=int(level), reason=reason
        ):
            return False
        if level <= self.level:
            return False
        self.level = level
        self.reason = reason
        self.detail = detail
        self._persist()
        logger.error("EMERGENCY level=%s reason=%s", int(level), reason)
        storage.append_risk_audit(self.conn, action="emergency_trigger", detail=reason)
        return True

    def trigger_and_apply(
        self,
        level: EmergencyLevel,
        adapter: Any,
        *,
        reason: str,
        detail: str | None = None,
        trigger_key: str | None = None,
        l3_reduce_pct: float = 100.0,
        market_type: str = "spot",
    ) -> dict[str, Any]:
        """Idempotent trigger plus immediate L2/L3 exchange actions when level rises."""
        upgraded = self.trigger(
            level, reason=reason, detail=detail, trigger_key=trigger_key
        )
        actions: dict[str, Any] = {}
        if upgraded and level >= EmergencyLevel.level_2:
            actions = self.apply_actions(
                adapter,
                l3_reduce_pct=l3_reduce_pct,
                market_type=market_type,
                auto_apply_l3=False,
            )
        return {"upgraded": upgraded, "actions": actions}

    def apply_actions(
        self,
        adapter: Any,
        *,
        l3_reduce_pct: float = 100.0,
        market_type: str = "spot",
        auto_apply_l3: bool = False,
    ) -> dict[str, Any]:
        """Run level-appropriate exchange actions (idempotent per trigger keys)."""
        out: dict[str, Any] = {"level": int(self.level)}
        if self.should_cancel_pending_entries_only():
            out["cancelled_entries"] = cancel_pending_entry_orders(self.conn, adapter)
        if self.should_reduce_positions():
            if auto_apply_l3:
                out["reduced_signals"] = execute_authorized_reduction(
                    self.conn,
                    adapter,
                    reduce_pct=l3_reduce_pct,
                    market_type=market_type,  # type: ignore[arg-type]
                )
            else:
                storage.append_risk_audit(
                    self.conn,
                    action="l3_reduce_skipped",
                    detail="auto_apply_l3=false",
                )
                out["l3_skipped"] = True
        return out

    def clear(self, *, admin_token: str | None = None) -> bool:
        if not admin_token:
            return False
        self.level = EmergencyLevel.none
        self.reason = None
        self.detail = None
        self._persist()
        storage.append_risk_audit(self.conn, action="emergency_clear", detail="admin")
        return True

    def clear_level_1(self, *, actor: str = "admin", source: str = "dashboard") -> bool:
        """Resume new entries. Only clears L1; L2/L3 stay until a higher-privilege clear."""
        if int(self.level) >= int(EmergencyLevel.level_2):
            return False
        if int(self.level) == int(EmergencyLevel.none):
            return True
        self.level = EmergencyLevel.none
        self.reason = None
        self.detail = None
        self._persist()
        from signalpilot.operator_audit import append_operator_audit

        append_operator_audit(
            self.conn,
            action="resume_l1",
            category="changes",
            actor=actor,
            source=source,
            detail="L1 cleared; new entries allowed",
        )
        return True

    def allows_new_entries(self) -> bool:
        return int(self.level) < int(EmergencyLevel.level_1)

    def should_cancel_pending_entries_only(self) -> bool:
        return int(self.level) >= int(EmergencyLevel.level_2)

    def should_reduce_positions(self) -> bool:
        return int(self.level) >= int(EmergencyLevel.level_3)