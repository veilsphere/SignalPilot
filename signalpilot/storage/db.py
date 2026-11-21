"""SQLite helpers for SignalPilot persistence."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def ensure_parent(db_path: Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)


def connect(db_path: Path) -> sqlite3.Connection:
    ensure_parent(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create schema for signals, risk, orders, and positions."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS processed_signals (
            id TEXT PRIMARY KEY,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            last_status TEXT,
            raw_hash TEXT,
            skip_reason TEXT,
            skipped_raw_hash TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_processed_signals_last_seen
            ON processed_signals(last_seen_at);

        CREATE TABLE IF NOT EXISTS risk_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            killed INTEGER NOT NULL DEFAULT 0,
            reason TEXT,
            equity_high_water REAL,
            session_realized_pnl REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS orders (
            client_order_id TEXT PRIMARY KEY,
            exchange_order_id TEXT,
            signal_id TEXT,
            leg TEXT,
            symbol TEXT,
            side TEXT,
            status TEXT,
            qty REAL,
            filled REAL,
            price REAL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_orders_signal ON orders(signal_id);
        CREATE INDEX IF NOT EXISTS idx_orders_exchange_id ON orders(exchange_order_id);

        CREATE TABLE IF NOT EXISTS positions (
            signal_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            side TEXT,
            qty REAL NOT NULL,
            entry_price REAL,
            status TEXT NOT NULL,
            has_stop INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    # Ensure a risk_state singleton row exists.
    cur = conn.execute("SELECT id FROM risk_state WHERE id = 1")
    if cur.fetchone() is None:
        conn.execute(
            "INSERT INTO risk_state (id, killed, reason, equity_high_water, "
            "session_realized_pnl, updated_at) VALUES (1, 0, NULL, NULL, 0, ?)",
            (_utc_now_iso(),),
        )
        conn.commit()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class ProcessedSignalRow:
    id: str
    first_seen_at: str
    last_seen_at: str
    last_status: str | None
    raw_hash: str | None
    skip_reason: str | None
    skipped_raw_hash: str | None


def get_processed(conn: sqlite3.Connection, signal_id: str) -> ProcessedSignalRow | None:
    cur = conn.execute(
        "SELECT id, first_seen_at, last_seen_at, last_status, raw_hash, "
        "skip_reason, skipped_raw_hash FROM processed_signals WHERE id = ?",
        (signal_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return ProcessedSignalRow(
        id=row["id"],
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        last_status=row["last_status"],
        raw_hash=row["raw_hash"],
        skip_reason=row["skip_reason"],
        skipped_raw_hash=row["skipped_raw_hash"],
    )


def upsert_processed(
    conn: sqlite3.Connection,
    *,
    signal_id: str,
    status: str | None,
    raw_hash: str,
    skip_reason: str | None = None,
    now_iso: str | None = None,
) -> tuple[bool, bool]:
    """Insert or update a processed signal.

    Returns ``(is_new, content_changed)``.
    Skipped signals are not retried unless ``raw_hash`` changes.
    """
    now = now_iso or _utc_now_iso()
    existing = get_processed(conn, signal_id)
    if existing is None:
        conn.execute(
            """
            INSERT INTO processed_signals
                (id, first_seen_at, last_seen_at, last_status, raw_hash,
                 skip_reason, skipped_raw_hash)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signal_id,
                now,
                now,
                status,
                raw_hash,
                skip_reason,
                raw_hash if skip_reason else None,
            ),
        )
        conn.commit()
        return True, True

    content_changed = existing.raw_hash != raw_hash or existing.last_status != status
    new_skip = skip_reason
    new_skipped_hash = existing.skipped_raw_hash
    if skip_reason:
        new_skipped_hash = raw_hash
    elif content_changed:
        # Payload changed: clear previous skip so filters re-run.
        new_skip = None
        new_skipped_hash = None
    else:
        new_skip = existing.skip_reason

    conn.execute(
        """
        UPDATE processed_signals
        SET last_seen_at = ?, last_status = ?, raw_hash = ?,
            skip_reason = ?, skipped_raw_hash = ?
        WHERE id = ?
        """,
        (now, status, raw_hash, new_skip, new_skipped_hash, signal_id),
    )
    conn.commit()
    return False, content_changed


def should_skip_unchanged(
    conn: sqlite3.Connection, signal_id: str, raw_hash: str
) -> str | None:
    """If previously skipped with the same payload hash, return the reason."""
    existing = get_processed(conn, signal_id)
    if existing is None:
        return None
    if existing.skip_reason and existing.skipped_raw_hash == raw_hash:
        return existing.skip_reason
    return None


def list_open_ids(conn: sqlite3.Connection) -> set[str]:
    """IDs last marked open (best-effort for disappearance detection)."""
    cur = conn.execute(
        "SELECT id FROM processed_signals WHERE last_status IN ('open', 'partial')"
    )
    return {row["id"] for row in cur.fetchall()}


def mark_inferred_closed(
    conn: sqlite3.Connection, signal_id: str, *, now_iso: str | None = None
) -> None:
    now = now_iso or _utc_now_iso()
    conn.execute(
        """
        UPDATE processed_signals
        SET last_seen_at = ?, last_status = 'closed'
        WHERE id = ?
        """,
        (now, signal_id),
    )
    conn.commit()


def fetch_all_processed(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT id, first_seen_at, last_seen_at, last_status, raw_hash, "
        "skip_reason, skipped_raw_hash FROM processed_signals ORDER BY last_seen_at DESC"
    )
    return [dict(row) for row in cur.fetchall()]


# -- risk state -----------------------------------------------------------------


@dataclass
class PersistedRiskState:
    killed: bool = False
    reason: str | None = None
    equity_high_water: float | None = None
    session_realized_pnl: float = 0.0


def load_risk_state(conn: sqlite3.Connection) -> PersistedRiskState:
    init_schema(conn)
    cur = conn.execute(
        "SELECT killed, reason, equity_high_water, session_realized_pnl "
        "FROM risk_state WHERE id = 1"
    )
    row = cur.fetchone()
    if row is None:
        return PersistedRiskState()
    return PersistedRiskState(
        killed=bool(row["killed"]),
        reason=row["reason"],
        equity_high_water=row["equity_high_water"],
        session_realized_pnl=float(row["session_realized_pnl"] or 0.0),
    )


def save_risk_state(conn: sqlite3.Connection, state: PersistedRiskState) -> None:
    init_schema(conn)
    conn.execute(
        """
        UPDATE risk_state
        SET killed = ?, reason = ?, equity_high_water = ?,
            session_realized_pnl = ?, updated_at = ?
        WHERE id = 1
        """,
        (
            1 if state.killed else 0,
            state.reason,
            state.equity_high_water,
            state.session_realized_pnl,
            _utc_now_iso(),
        ),
    )
    conn.commit()


# -- orders / positions ---------------------------------------------------------


def upsert_order(
    conn: sqlite3.Connection,
    *,
    client_order_id: str,
    exchange_order_id: str | None,
    signal_id: str | None,
    leg: str | None,
    symbol: str | None,
    side: str | None,
    status: str | None,
    qty: float | None,
    filled: float | None,
    price: float | None,
) -> None:
    now = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO orders (
            client_order_id, exchange_order_id, signal_id, leg, symbol, side,
            status, qty, filled, price, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(client_order_id) DO UPDATE SET
            exchange_order_id=excluded.exchange_order_id,
            status=excluded.status,
            filled=excluded.filled,
            price=excluded.price,
            updated_at=excluded.updated_at
        """,
        (
            client_order_id,
            exchange_order_id,
            signal_id,
            leg,
            symbol,
            side,
            status,
            qty,
            filled,
            price,
            now,
            now,
        ),
    )
    conn.commit()


def get_order_by_client_id(
    conn: sqlite3.Connection, client_order_id: str
) -> dict[str, Any] | None:
    cur = conn.execute("SELECT * FROM orders WHERE client_order_id = ?", (client_order_id,))
    row = cur.fetchone()
    return dict(row) if row else None


def list_open_orders(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT * FROM orders WHERE status IN ('open', 'partial', 'new', 'created')"
    )
    return [dict(r) for r in cur.fetchall()]


def upsert_position(
    conn: sqlite3.Connection,
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    qty: float,
    entry_price: float | None,
    status: str,
    has_stop: bool,
) -> None:
    conn.execute(
        """
        INSERT INTO positions (
            signal_id, symbol, side, qty, entry_price, status, has_stop, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(signal_id) DO UPDATE SET
            qty=excluded.qty,
            entry_price=excluded.entry_price,
            status=excluded.status,
            has_stop=excluded.has_stop,
            updated_at=excluded.updated_at
        """,
        (
            signal_id,
            symbol,
            side,
            qty,
            entry_price,
            status,
            1 if has_stop else 0,
            _utc_now_iso(),
        ),
    )
    conn.commit()


def get_position(conn: sqlite3.Connection, signal_id: str) -> dict[str, Any] | None:
    cur = conn.execute("SELECT * FROM positions WHERE signal_id = ?", (signal_id,))
    row = cur.fetchone()
    return dict(row) if row else None


def list_open_positions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.execute("SELECT * FROM positions WHERE status = 'open'")
    return [dict(r) for r in cur.fetchall()]
