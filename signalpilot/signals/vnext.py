"""MyTraderBot vNext signal actions (backward compatible with v2 normalize)."""

from __future__ import annotations

import json
import logging
import sqlite3
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from signalpilot.execution.states import SignalState
from signalpilot.execution.transition import transition_signal
from signalpilot.signals.models import normalize_signal
from signalpilot.storage import db as storage

if TYPE_CHECKING:
    from signalpilot.execution.manager import ExecutionManager

logger = logging.getLogger(__name__)


class SignalAction(StrEnum):
    open = "OPEN"
    update = "UPDATE"
    cancel = "CANCEL"
    close = "CLOSE"
    reduce = "REDUCE"
    move_stop = "MOVE_STOP"
    pause = "PAUSE"
    resume = "RESUME"
    emergency = "EMERGENCY"
    ingest = "INGEST"


def parse_envelope(raw: dict[str, Any]) -> tuple[SignalAction, int | None, dict[str, Any]]:
    action_raw = str(raw.get("action") or "INGEST").upper()
    try:
        action = SignalAction(action_raw)
    except ValueError:
        action = SignalAction.ingest
    rev = raw.get("revision")
    revision = int(rev) if rev is not None else None
    inner = raw.get("signal") if isinstance(raw.get("signal"), dict) else raw
    return action, revision, inner


def revision_conflict(conn: sqlite3.Connection, signal_id: str, revision: int | None) -> bool:
    if revision is None:
        return False
    prev = storage.get_signal_revision(conn, signal_id)
    if prev is not None and revision <= prev:
        return True
    return False


def dispatch_vnext(
    conn: sqlite3.Connection,
    raw: dict[str, Any],
    manager: ExecutionManager,
) -> dict[str, Any]:
    action, revision, inner = parse_envelope(raw)
    transition_signal(
        conn,
        signal_id=str(inner.get("id") or inner.get("signal_id") or "?"),
        from_state=None,
        to_state=SignalState.received,
    )
    signal = normalize_signal(inner)
    if signal is None:
        transition_signal(
            conn,
            signal_id=str(inner.get("id") or "unknown"),
            from_state=SignalState.received.value,
            to_state=SignalState.rejected,
            detail="normalize_failed",
        )
        return {"ok": False, "reason": "normalize_failed"}

    if revision_conflict(conn, signal.id, revision):
        return {"ok": False, "reason": "revision_conflict", "signal_id": signal.id}

    if revision is not None:
        storage.set_signal_revision(conn, signal.id, revision)

    transition_signal(
        conn,
        signal_id=signal.id,
        from_state=SignalState.received.value,
        to_state=SignalState.validated,
    )

    if action == SignalAction.pause:
        manager.pause()
        return {"ok": True, "action": action.value}
    if action == SignalAction.resume:
        manager.start()
        return {"ok": True, "action": action.value}
    if action == SignalAction.emergency:
        from signalpilot.emergency.engine import EmergencyLevel

        fired = manager.emergency.trigger(
            EmergencyLevel.level_2,
            reason="signal_emergency",
            detail=json.dumps(raw)[:200],
            trigger_key=f"signal_emergency:{signal.id}",
        )
        if fired:
            manager.emergency.apply_actions(
                manager.adapter,
                l3_reduce_pct=manager.config.emergency.l3_reduce_pct,
                market_type=manager.config.exchange.market_type,
                auto_apply_l3=manager.config.emergency.auto_apply_l3,
            )
        return {"ok": True, "action": action.value, "applied": fired}

    if action == SignalAction.cancel:
        transition_signal(
            conn, signal_id=signal.id, from_state=None, to_state=SignalState.cancelled
        )
        return manager.handle_site_close(signal, inferred=False)

    if action == SignalAction.close:
        transition_signal(
            conn, signal_id=signal.id, from_state=None, to_state=SignalState.cancelled
        )
        return manager.handle_site_close(signal, inferred=False)

    if action == SignalAction.reduce:
        pct = float(raw.get("reduce_pct") or raw.get("allocation_pct") or 50.0)
        transition_signal(conn, signal_id=signal.id, from_state=None, to_state=SignalState.approved)
        return manager.handle_reduce(signal, reduce_pct=pct)

    if action == SignalAction.move_stop:
        transition_signal(conn, signal_id=signal.id, from_state=None, to_state=SignalState.approved)
        return manager.handle_move_stop(signal)

    if action in (SignalAction.open, SignalAction.update, SignalAction.ingest):
        transition_signal(conn, signal_id=signal.id, from_state=None, to_state=SignalState.queued)
        transition_signal(
            conn,
            signal_id=signal.id,
            from_state=SignalState.queued.value,
            to_state=SignalState.approved,
        )
        if action == SignalAction.update:
            return manager.handle_signal_update(signal)
        return manager.handle_signal_opened(signal)

    return {"ok": False, "reason": "unknown_action"}
