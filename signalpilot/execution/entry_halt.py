"""Persist an operator halt that blocks NEW entries until an explicit resume.

Used by stop-all, and shared with the emergency L1 pause path. Protective
actions (stops, take-profits, closes, fill monitoring) are not gated here.
The running worker re-reads this state on every entry attempt so a halt
issued from the dashboard, Telegram, or CLI takes effect immediately.
"""

from __future__ import annotations

import sqlite3
from typing import Any
from uuid import uuid4

from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.execution.follow_api import is_binding_emergency_reason
from signalpilot.operator_audit import append_operator_audit
from signalpilot.storage import db as storage

REASON_STOP_ALL = "operator_stop_all"


def halt_new_entries(
    conn: sqlite3.Connection,
    *,
    reason: str = REASON_STOP_ALL,
    actor: str,
    source: str,
    detail: str | None = None,
) -> bool:
    """Block new entries (persisted). Idempotent if already halted with a binding reason."""
    storage.init_schema(conn)
    engine = EmergencyEngine(conn)
    note = detail or source
    if engine.allows_new_entries():
        engine.trigger(
            EmergencyLevel.level_1,
            reason=reason,
            detail=note,
            trigger_key=f"{source}:{reason}:{uuid4().hex[:12]}",
        )
    elif not is_binding_emergency_reason(engine.reason):
        # Already L1+ but the reason would be ignored under follow_api — stamp an operator reason.
        engine.reason = reason
        engine.detail = note
        engine._persist()
    append_operator_audit(
        conn,
        action="entries_halted",
        category="changes",
        actor=actor,
        source=source,
        detail=f"{reason} {note}".strip(),
    )
    return not EmergencyEngine(conn).allows_new_entries()


def resume_new_entries(
    conn: sqlite3.Connection,
    *,
    actor: str,
    source: str,
) -> dict[str, Any]:
    """Clear an L1 / stop-all halt. Does not clear L2/L3 or the kill switch."""
    storage.init_schema(conn)
    engine = EmergencyEngine(conn)
    if int(engine.level) >= int(EmergencyLevel.level_2):
        return {"ok": False, "reason": f"emergency_l{int(engine.level)}"}
    risk = storage.load_risk_state(conn)
    if risk.killed:
        return {"ok": False, "reason": "killed"}
    ok = engine.clear_level_1(actor=actor, source=source)
    return {"ok": bool(ok), "reason": None if ok else "resume_failed"}


def halt_reason_for_gate(engine: EmergencyEngine) -> str:
    """Machine reason for the dashboard / Telegram entry-gate line."""
    if engine.allows_new_entries():
        return "open"
    text = str(engine.reason or "")
    if text.startswith("operator_stop_all"):
        return "stop_all"
    return f"emergency_l{int(engine.level)}"
