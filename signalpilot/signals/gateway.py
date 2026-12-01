"""Durable signal queue with idempotency and DLQ."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime

from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


def idempotency_key_for(signal: NormalizedSignal) -> str:
    """Stable dedupe key: signal id + content hash."""
    return f"{signal.id}:{signal.raw_hash()}"


def enqueue_signal(
    conn: sqlite3.Connection,
    signal: NormalizedSignal,
    *,
    priority: int = 0,
) -> tuple[bool, int | None]:
    expires = signal.expires_at.isoformat() if signal.expires_at else None
    payload = signal.model_dump_json()
    key = idempotency_key_for(signal)
    return storage.enqueue_signal(
        conn,
        signal_id=signal.id,
        idempotency_key=key,
        payload_json=payload,
        priority=priority,
        expires_at=expires,
    )


def drain_queue(
    conn: sqlite3.Connection,
    handler: Callable[[NormalizedSignal], None],
    *,
    max_items: int = 50,
) -> int:
    """Process pending rows; poison messages go to DLQ after max attempts."""
    storage.mark_queue_expired(conn)
    processed = 0
    for _ in range(max_items):
        row = storage.claim_next_queue_row(conn)
        if row is None:
            break
        try:
            signal = NormalizedSignal.model_validate_json(row["payload_json"])
        except Exception as exc:
            storage.move_queue_to_dlq(
                conn,
                signal_id=str(row["signal_id"]),
                idempotency_key=str(row["idempotency_key"]),
                payload_json=str(row["payload_json"]),
                error_reason=f"parse_error:{exc}",
                attempts=int(row["attempts"]),
            )
            continue
        if signal.expires_at and signal.expires_at <= datetime.now(UTC):
            storage.complete_queue_row(conn, int(row["id"]), status="expired")
            continue
        try:
            handler(signal)
        except Exception as exc:
            attempts = int(row["attempts"])
            if attempts >= 3:
                storage.move_queue_to_dlq(
                    conn,
                    signal_id=signal.id,
                    idempotency_key=str(row["idempotency_key"]),
                    payload_json=str(row["payload_json"]),
                    error_reason=str(exc),
                    attempts=attempts,
                )
            else:
                conn.execute(
                    "UPDATE signal_queue SET status = 'pending', updated_at = ? WHERE id = ?",
                    (datetime.now(UTC).isoformat(), row["id"]),
                )
                conn.commit()
            logger.warning("queue handler failed signal=%s: %s", signal.id, exc)
            continue
        storage.complete_queue_row(conn, int(row["id"]))
        processed += 1
    return processed


def ingest_json_line(conn: sqlite3.Connection, raw: dict[str, object]) -> tuple[bool, str | None]:
    """vNext-style envelope: optional action field; falls back to normalize-only queue."""
    from signalpilot.signals.models import normalize_signal

    action = str(raw.get("action") or "INGEST").upper()
    if action in ("CANCEL", "CLOSE", "PAUSE", "EMERGENCY"):
        storage.append_risk_audit(conn, action=f"signal_action:{action}", detail=json.dumps(raw)[:500])
    inner = raw.get("signal") if isinstance(raw.get("signal"), dict) else raw
    signal = normalize_signal(inner)
    if signal is None:
        return False, "normalize_failed"
    is_new, _ = enqueue_signal(
        conn, signal, priority=signal.rank if signal.rank is not None else 0
    )
    return is_new, None