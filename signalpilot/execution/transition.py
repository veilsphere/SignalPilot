"""Validated state-machine transitions with audit trail."""

from __future__ import annotations

import sqlite3

from signalpilot.execution.states import OrderState, PositionState, SignalState
from signalpilot.storage import db as storage

_ORDER_ALLOWED: dict[OrderState, frozenset[OrderState]] = {
    OrderState.created: frozenset({OrderState.submitting, OrderState.cancelled}),
    OrderState.submitting: frozenset(
        {OrderState.acknowledged, OrderState.unknown, OrderState.rejected, OrderState.cancelled}
    ),
    OrderState.acknowledged: frozenset(
        {OrderState.partially_filled, OrderState.filled, OrderState.cancelled, OrderState.unknown}
    ),
    OrderState.partially_filled: frozenset(
        {OrderState.filled, OrderState.cancelled, OrderState.unknown}
    ),
    OrderState.unknown: frozenset(
        {OrderState.acknowledged, OrderState.filled, OrderState.cancelled, OrderState.rejected}
    ),
}

_POSITION_ALLOWED: dict[PositionState, frozenset[PositionState]] = {
    PositionState.pending_entry: frozenset({PositionState.open, PositionState.closed}),
    PositionState.open: frozenset(
        {
            PositionState.protected,
            PositionState.unprotected,
            PositionState.partially_closed,
            PositionState.closing,
            PositionState.closed,
        }
    ),
    PositionState.unprotected: frozenset(
        {PositionState.protected, PositionState.closing, PositionState.closed}
    ),
    PositionState.protected: frozenset(
        {
            PositionState.partially_closed,
            PositionState.unprotected,
            PositionState.closing,
            PositionState.closed,
        }
    ),
    PositionState.partially_closed: frozenset(
        {PositionState.protected, PositionState.closing, PositionState.closed}
    ),
    PositionState.closing: frozenset({PositionState.closed, PositionState.error}),
    PositionState.closed: frozenset(),
    PositionState.error: frozenset({PositionState.reconciling, PositionState.closed}),
    PositionState.reconciling: frozenset(
        {PositionState.open, PositionState.protected, PositionState.closed, PositionState.error}
    ),
}

_SIGNAL_ALLOWED: dict[SignalState, frozenset[SignalState]] = {
    SignalState.received: frozenset(
        {SignalState.validated, SignalState.rejected, SignalState.expired}
    ),
    SignalState.validated: frozenset({SignalState.queued, SignalState.rejected}),
    SignalState.queued: frozenset(
        {SignalState.approved, SignalState.cancelled, SignalState.expired}
    ),
    SignalState.approved: frozenset({SignalState.cancelled, SignalState.expired}),
}


def transition_order(
    conn: sqlite3.Connection,
    *,
    client_order_id: str,
    from_state: str | None,
    to_state: OrderState,
    detail: str | None = None,
) -> bool:
    if from_state:
        try:
            frm = OrderState(from_state.upper())
        except ValueError:
            frm = None
        if frm and frm in _ORDER_ALLOWED and to_state not in _ORDER_ALLOWED[frm]:
            storage.append_risk_audit(
                conn,
                action="invalid_order_transition",
                detail=f"{frm}->{to_state}:{client_order_id}",
            )
            return False
    storage.append_state_transition(
        conn,
        entity_type="order",
        entity_id=client_order_id,
        from_state=from_state,
        to_state=to_state.value,
        detail=detail,
    )
    return True


def transition_position(
    conn: sqlite3.Connection,
    *,
    signal_id: str,
    from_state: str | None,
    to_state: PositionState,
    detail: str | None = None,
) -> bool:
    if from_state:
        try:
            frm = PositionState(from_state.upper())
        except ValueError:
            frm = None
        if frm and frm in _POSITION_ALLOWED and to_state not in _POSITION_ALLOWED[frm]:
            storage.append_risk_audit(
                conn, action="invalid_position_transition", detail=f"{frm}->{to_state}:{signal_id}"
            )
            return False
    storage.append_state_transition(
        conn,
        entity_type="position",
        entity_id=signal_id,
        from_state=from_state,
        to_state=to_state.value,
        detail=detail,
    )
    return True


def transition_signal(
    conn: sqlite3.Connection,
    *,
    signal_id: str,
    from_state: str | None,
    to_state: SignalState,
    detail: str | None = None,
) -> bool:
    if from_state:
        try:
            frm = SignalState(from_state.upper())
        except ValueError:
            frm = None
        if frm and frm in _SIGNAL_ALLOWED and to_state not in _SIGNAL_ALLOWED[frm]:
            storage.append_risk_audit(
                conn,
                action="invalid_signal_transition",
                detail=f"{frm}->{to_state}:{signal_id}",
            )
            return False
    storage.append_state_transition(
        conn,
        entity_type="signal",
        entity_id=signal_id,
        from_state=from_state,
        to_state=to_state.value,
        detail=detail,
    )
    return True
