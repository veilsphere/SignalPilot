"""Build Telegram context from sqlite (no secrets)."""

from __future__ import annotations

import sqlite3
from typing import Any

from signalpilot.storage import db as storage


def context_from_db(conn: sqlite3.Connection, *, mode: str, state: str) -> dict[str, Any]:
    storage.init_schema(conn)
    risk = storage.load_risk_state(conn)
    emerg = storage.load_emergency(conn)
    regime = storage.load_market_regime(conn)
    return {
        "mode": mode,
        "state": state,
        "killed": risk.killed,
        "session_pnl": risk.session_realized_pnl,
        "emergency_level": emerg.level,
        "regime": regime.state,
        "open_positions": len(storage.list_open_positions(conn)),
        "open_orders": len(storage.list_open_orders(conn)),
        "reconciled": True,
        "balance": "n/a",
    }