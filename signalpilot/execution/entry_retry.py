"""Paced re-checks for entries blocked by price or funds.

A signal that is open on the site but not enterable *right now* (price away
from entry, not enough balance / margin, size below the venue minimum) is
re-checked later on the same payload. Without pacing that happened on every
poll: one ticker / balance (or even order) call per signal every 15 s.

* ``near``  - price / entry-zone checks (keeps the "enter if price returns"
  rule): at most every :data:`NEAR_RECHECK_SECONDS`.
* ``funds`` - balance / margin / minimum-size blocks and venue balance
  rejects: exponential backoff 60 s -> 30 min.

State lives in ``entry_recheck`` (survives restarts); a material payload change
or a successful entry clears it.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from signalpilot.execution.near_entry import _AFTER_MAX_AGE

NEAR_RECHECK_SECONDS = 30.0
FUNDS_BASE_SECONDS = 60.0
FUNDS_MAX_SECONDS = 1800.0

_NEAR_PREFIXES = (
    "price_not_near_entry",
    "price_outside_entry_zone",
    "entry_price_unavailable",
)
_FUNDS_MARKERS = (
    "insufficient",
    "balance",
    "200004",  # KuCoin: Balance insufficient
    "below_min_amount",
    "below_min_cost",
    "free_margin_unavailable",
    "margin_exceeds_equity",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entry_recheck (
    signal_id TEXT PRIMARY KEY,
    reason TEXT,
    policy TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at TEXT,
    updated_at TEXT
)
"""


def recheck_policy(reason: str | None) -> str | None:
    text = str(reason or "").strip().lower()
    if not text:
        return None
    # After the grace window, not-near is terminal until the site changes levels or closes.
    if text.endswith(_AFTER_MAX_AGE):
        return None
    if text.startswith(_NEAR_PREFIXES):
        return "near"
    if any(m in text for m in _FUNDS_MARKERS):
        return "funds"
    return None


def _now() -> datetime:
    return datetime.now(UTC)


def _ensure(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA)


def is_due(conn: sqlite3.Connection, signal_id: str, *, now: datetime | None = None) -> bool:
    _ensure(conn)
    row = conn.execute(
        "SELECT next_at FROM entry_recheck WHERE signal_id = ?", (signal_id,)
    ).fetchone()
    if row is None or not row[0]:
        return True
    try:
        due = datetime.fromisoformat(str(row[0]))
    except ValueError:
        return True
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    return (now or _now()) >= due


def record_block(
    conn: sqlite3.Connection, signal_id: str, reason: str, *, now: datetime | None = None
) -> float | None:
    """Schedule the next re-check after a paced block. Returns the wait (s)."""
    policy = recheck_policy(reason)
    if policy is None:
        return None
    _ensure(conn)
    now = now or _now()
    row = conn.execute(
        "SELECT policy, attempts FROM entry_recheck WHERE signal_id = ?", (signal_id,)
    ).fetchone()
    attempts = (int(row[1] or 0) + 1) if row is not None and row[0] == policy else 1
    if policy == "near":
        wait = NEAR_RECHECK_SECONDS
    else:
        wait = min(FUNDS_MAX_SECONDS, FUNDS_BASE_SECONDS * 2 ** (attempts - 1))
    conn.execute(
        """
        INSERT INTO entry_recheck (signal_id, reason, policy, attempts, next_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(signal_id) DO UPDATE SET
            reason = excluded.reason, policy = excluded.policy,
            attempts = excluded.attempts, next_at = excluded.next_at,
            updated_at = excluded.updated_at
        """,
        (
            signal_id,
            str(reason)[:200],
            policy,
            attempts,
            (now + timedelta(seconds=wait)).isoformat(),
            now.isoformat(),
        ),
    )
    conn.commit()
    return wait


def clear(conn: sqlite3.Connection, signal_id: str) -> None:
    _ensure(conn)
    conn.execute("DELETE FROM entry_recheck WHERE signal_id = ?", (signal_id,))
    conn.commit()
