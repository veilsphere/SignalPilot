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
    """Create schema used by Phase 1+ (processed signals). Later phases add more tables."""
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
        """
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
        "SELECT id FROM processed_signals WHERE last_status = 'open'"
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
