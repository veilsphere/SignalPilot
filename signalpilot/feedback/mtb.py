"""Transactional feedback to MyTraderBot (outbox + HTTP)."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

import httpx

from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

ALLOWED_EVENTS = frozenset(
    {
        "SIGNAL_RECEIVED",
        "SIGNAL_REJECTED",
        "ORDER_SUBMITTED",
        "ORDER_FILLED",
        "ENTRY_EXPIRED",
        "POSITION_OPENED",
        "PROTECTION_CONFIRMED",
        "RISK_REJECTED",
        "EMERGENCY_TRIGGERED",
    }
)


def record_event(conn: sqlite3.Connection, event_type: str, payload: dict[str, Any]) -> int:
    if event_type not in ALLOWED_EVENTS:
        raise ValueError(f"event_type not allowed: {event_type}")
    safe = {k: v for k, v in payload.items() if k not in ("api_key", "secret", "passphrase")}
    return storage.enqueue_feedback(conn, event_type=event_type, payload_json=json.dumps(safe))


def flush_outbox(
    conn: sqlite3.Connection,
    *,
    base_url: str,
    api_key: str | None,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """POST pending events to ``/ext/execution-events`` (best-effort)."""
    if not api_key:
        return 0
    sent = 0
    client = httpx.Client(base_url=base_url, transport=transport, timeout=20.0)
    try:
        for row in storage.list_pending_feedback(conn):
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            resp = client.post(
                "/ext/execution-events",
                content=row["payload_json"].encode("utf-8"),
                headers=headers,
            )
            if resp.status_code < 300:
                storage.mark_feedback_sent(conn, int(row["id"]))
                sent += 1
            else:
                logger.warning("feedback send failed id=%s http=%s", row["id"], resp.status_code)
    finally:
        client.close()
    return sent