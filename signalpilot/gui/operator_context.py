"""Operator glance metrics for sticky bar and overview (no secrets)."""

from __future__ import annotations

import sqlite3
from typing import Any

from signalpilot.config import AppConfig, Mode
from signalpilot.emergency.engine import EmergencyEngine
from signalpilot.execution.guardian import audit_protection
from signalpilot.execution.unknown_guard import count_unresolved_unknown
from signalpilot.gui.botctl import BotStatus
from signalpilot.storage import db as storage


def operator_glance(
    conn: sqlite3.Connection,
    *,
    cfg: AppConfig,
    bot: BotStatus,
    killed: bool,
) -> dict[str, Any]:
    emerg_engine = EmergencyEngine(conn)
    emerg = storage.load_emergency(conn)
    guardian = audit_protection(conn)
    open_positions = storage.list_open_positions(conn)
    protected = sum(1 for p in open_positions if p.get("has_stop"))
    unresolved_unknown = count_unresolved_unknown(conn)
    critical = len(guardian.unprotected) + unresolved_unknown + (1 if killed else 0)

    entry_open = emerg_engine.allows_new_entries() and not killed and bot.running
    reconcile_state = "unavailable"
    if bot.running:
        row = conn.execute(
            "SELECT created_at FROM risk_audit WHERE action LIKE '%reconcile%' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        reconcile_state = "ok" if row else "pending"

    mode = cfg.mode.value
    armed = mode == Mode.live.value and not killed
    return {
        "emerg_level": int(emerg.level),
        "emerg_reason": emerg.reason,
        "entry_gate_open": entry_open,
        "open_positions_count": len(open_positions),
        "protected_count": protected,
        "unresolved_unknown": unresolved_unknown,
        "critical_count": critical,
        "reconcile_state": reconcile_state,
        "armed_label": "armed" if armed else "disarmed",
        "unprotected_signals": guardian.unprotected,
    }


def db_conn_for_cfg(cfg: AppConfig, data_dir: Any) -> sqlite3.Connection:
    path = cfg.db_path or data_dir / "signalpilot.db"
    conn = storage.connect(path)
    storage.init_schema(conn)
    return conn