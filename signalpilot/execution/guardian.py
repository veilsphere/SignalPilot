"""Position protection integrity checks."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass

from signalpilot.execution.states import PositionState
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


@dataclass
class GuardianReport:
    unprotected: list[str]
    repaired: list[str]


def audit_protection(conn: sqlite3.Connection) -> GuardianReport:
    report = GuardianReport(unprotected=[], repaired=[])
    for row in storage.list_open_positions(conn):
        signal_id = str(row["signal_id"])
        has_stop = bool(row.get("has_stop"))
        if not has_stop:
            report.unprotected.append(signal_id)
            storage.upsert_position(
                conn,
                signal_id=signal_id,
                symbol=str(row["symbol"]),
                side=row.get("side"),
                qty=float(row["qty"]),
                entry_price=row.get("entry_price"),
                status=PositionState.unprotected.value,
                has_stop=False,
            )
            storage.append_state_transition(
                conn,
                entity_type="position",
                entity_id=signal_id,
                from_state=PositionState.open.value,
                to_state=PositionState.unprotected.value,
                detail="missing_stop",
            )
    return report