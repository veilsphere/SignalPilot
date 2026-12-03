"""GET /ext/signals/{id} failure tracking (never infer closes from 403/404/timeouts)."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from signalpilot.notify import templates as tpl

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mtb_signal_lookup_state (
    signal_id TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    first_failure_at TEXT,
    last_status_code INTEGER,
    last_error TEXT,
    alerted INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
)
"""

UNKNOWN_STATUS_CODES = frozenset({403, 404})


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)
    conn.commit()


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def is_unknown_lookup_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None
    return code in UNKNOWN_STATUS_CODES


def record_lookup_success(conn: sqlite3.Connection, signal_id: str) -> None:
    ensure_schema(conn)
    conn.execute("DELETE FROM mtb_signal_lookup_state WHERE signal_id = ?", (signal_id,))
    conn.commit()


def get_state(conn: sqlite3.Connection, signal_id: str) -> dict[str, Any] | None:
    ensure_schema(conn)
    row = conn.execute(
        "SELECT * FROM mtb_signal_lookup_state WHERE signal_id = ?", (signal_id,)
    ).fetchone()
    if row is None:
        return None
    return dict(row) if isinstance(row, sqlite3.Row) else None


def record_lookup_failure(
    conn: sqlite3.Connection,
    signal_id: str,
    *,
    status_code: int | None,
    now: datetime | None = None,
    held: bool = False,
    alert_checks: int = 3,
    min_span_seconds: float = 15 * 60,
    notify: Callable[[str], Any] | None = None,
    lang: str = "en",
    symbol: str | None = None,
    side: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Bump consecutive failures; optionally fire one persistent-404 alert for held rows."""
    ensure_schema(conn)
    now = now or datetime.now(UTC)
    prev = get_state(conn, signal_id) or {}
    fails = int(prev.get("consecutive_failures") or 0) + 1
    first = _parse(prev.get("first_failure_at")) or now
    alerted = int(prev.get("alerted") or 0)
    conn.execute(
        """
        INSERT INTO mtb_signal_lookup_state
            (signal_id, consecutive_failures, first_failure_at, last_status_code,
             last_error, alerted, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(signal_id) DO UPDATE SET
            consecutive_failures = excluded.consecutive_failures,
            first_failure_at = excluded.first_failure_at,
            last_status_code = excluded.last_status_code,
            last_error = excluded.last_error,
            updated_at = excluded.updated_at
        """,
        (
            signal_id,
            fails,
            _iso(first),
            status_code,
            (error or "")[:300] or None,
            alerted,
            _iso(now),
        ),
    )
    conn.commit()
    span = (now - first).total_seconds()
    should_alert = (
        held
        and status_code == 404
        and fails >= max(1, int(alert_checks))
        and span >= float(min_span_seconds)
        and alerted == 0
        and notify is not None
    )
    if should_alert:
        text = tpl.render_signal_unreachable(
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            failures=fails,
            lang=lang,
        )
        try:
            notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("persistent 404 alert failed signal=%s: %s", signal_id, exc)
        conn.execute(
            "UPDATE mtb_signal_lookup_state SET alerted = 1, updated_at = ? WHERE signal_id = ?",
            (_iso(now), signal_id),
        )
        conn.commit()
        alerted = 1
    return {
        "consecutive_failures": fails,
        "first_failure_at": _iso(first),
        "alerted": alerted,
        "span_seconds": span,
    }


def backoff_seconds(failures: int, *, base: float = 15.0, cap: float = 600.0) -> float:
    """Exponential backoff capped at ~10 minutes."""
    return min(float(cap), float(base) * (2 ** max(0, int(failures))))
