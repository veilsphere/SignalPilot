"""Formal signal, order, and position state enums (Phase 2+)."""

from __future__ import annotations

from enum import StrEnum


class SignalState(StrEnum):
    received = "RECEIVED"
    validated = "VALIDATED"
    rejected = "REJECTED"
    queued = "QUEUED"
    approved = "APPROVED"
    expired = "EXPIRED"
    cancelled = "CANCELLED"


class OrderState(StrEnum):
    created = "CREATED"
    submitting = "SUBMITTING"
    acknowledged = "ACKNOWLEDGED"
    partially_filled = "PARTIALLY_FILLED"
    filled = "FILLED"
    cancel_pending = "CANCEL_PENDING"
    cancelled = "CANCELLED"
    rejected = "REJECTED"
    unknown = "UNKNOWN"


class PositionState(StrEnum):
    pending_entry = "PENDING_ENTRY"
    open = "OPEN"
    unprotected = "UNPROTECTED"
    protected = "PROTECTED"
    partially_closed = "PARTIALLY_CLOSED"
    closing = "CLOSING"
    closed = "CLOSED"
    reconciling = "RECONCILING"
    error = "ERROR"


TERMINAL_ORDER_STATES = frozenset(
    {OrderState.filled, OrderState.cancelled, OrderState.rejected}
)

BLOCKING_ORDER_STATES = frozenset({OrderState.unknown, OrderState.submitting})