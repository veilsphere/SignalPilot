"""SQLite helpers for SignalPilot persistence."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def ensure_parent(db_path: Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)


def connect(db_path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    ensure_parent(db_path)
    conn = sqlite3.connect(str(db_path), check_same_thread=check_same_thread)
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

        CREATE TABLE IF NOT EXISTS signal_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            expires_at TEXT,
            received_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_signal_queue_status ON signal_queue(status);

        CREATE TABLE IF NOT EXISTS signal_dlq (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            error_reason TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            moved_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS webhook_replay (
            delivery_id TEXT PRIMARY KEY,
            seen_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS risk_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            detail TEXT,
            config_version INTEGER,
            created_at TEXT NOT NULL,
            category TEXT,
            actor TEXT,
            source TEXT
        );

        CREATE TABLE IF NOT EXISTS state_transitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            from_state TEXT,
            to_state TEXT NOT NULL,
            detail TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS market_regime (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL DEFAULT 'UNKNOWN',
            source TEXT,
            revision INTEGER,
            confidence REAL,
            expires_at TEXT,
            received_at TEXT NOT NULL,
            label_v1 TEXT,
            macro_state TEXT,
            breadth_state TEXT,
            highvol_dir TEXT,
            candle_close_time TEXT,
            as_of TEXT
        );

        CREATE TABLE IF NOT EXISTS emergency_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            level INTEGER NOT NULL DEFAULT 0,
            reason TEXT,
            detail TEXT,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS mtb_feedback_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            sent_at TEXT,
            execution_mode TEXT,
            event_id TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT,
            last_error TEXT
        );

        CREATE TABLE IF NOT EXISTS emergency_triggers (
            trigger_key TEXT PRIMARY KEY,
            level INTEGER NOT NULL,
            reason TEXT NOT NULL,
            fired_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS exchange_order_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            venue TEXT NOT NULL,
            market_type TEXT,
            symbol TEXT,
            side TEXT,
            leg TEXT,
            intent TEXT NOT NULL,
            outcome TEXT NOT NULL,
            client_order_id TEXT,
            exchange_order_id TEXT,
            qty TEXT,
            price TEXT,
            signal_id TEXT,
            venue_code TEXT,
            venue_message TEXT,
            request_id TEXT,
            http_status TEXT,
            detail TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_exchange_order_events_client
            ON exchange_order_events(client_order_id);
        CREATE INDEX IF NOT EXISTS idx_exchange_order_events_created
            ON exchange_order_events(created_at DESC);

        CREATE TABLE IF NOT EXISTS decision_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            correlation_id TEXT,
            signal_id TEXT,
            symbol TEXT,
            side TEXT,
            mode TEXT,
            outcome TEXT,
            reason TEXT,
            rejection_stage TEXT,
            policy_version INTEGER,
            cap_source TEXT,
            equity_usdt REAL,
            cap_pct REAL,
            budget_usdt REAL,
            open_risk_usdt REAL,
            pending_risk_usdt REAL,
            remaining_usdt REAL,
            requested_risk_usdt REAL,
            shortfall_usdt REAL,
            qty_before_rounding REAL,
            qty_after_rounding REAL,
            state_freshness TEXT,
            contributors_json TEXT,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_decision_snapshots_signal
            ON decision_snapshots(signal_id);
        CREATE INDEX IF NOT EXISTS idx_decision_snapshots_created
            ON decision_snapshots(created_at DESC);
        """
    )
    conn.commit()
    _migrate_schema(conn)
    # Ensure singleton rows exist.
    cur = conn.execute("SELECT id FROM risk_state WHERE id = 1")
    if cur.fetchone() is None:
        conn.execute(
            "INSERT INTO risk_state (id, killed, reason, equity_high_water, "
            "session_realized_pnl, updated_at) VALUES (1, 0, NULL, NULL, 0, ?)",
            (_utc_now_iso(),),
        )
        conn.commit()
    for table, default in (
        ("market_regime", ("UNKNOWN",)),
        ("emergency_state", (0,)),
    ):
        cur = conn.execute(f"SELECT id FROM {table} WHERE id = 1")
        if cur.fetchone() is None:
            if table == "market_regime":
                conn.execute(
                    "INSERT INTO market_regime (id, state, received_at) VALUES (1, 'UNKNOWN', ?)",
                    (_utc_now_iso(),),
                )
            else:
                conn.execute(
                    "INSERT INTO emergency_state (id, level, updated_at) VALUES (1, ?, ?)",
                    (*default, _utc_now_iso()),
                )
            conn.commit()
    _migrate_seeded_normal_regime(conn)


def _migrate_seeded_normal_regime(conn: sqlite3.Connection) -> None:
    """Replace a leftover schema seed of NORMAL (no ingest) with UNKNOWN.

    A real MyTraderBot ingest always stores source='mtb_api' (or another source)
    and writes a regime state_transition. Do not rewrite those rows.
    """
    cur = conn.execute("SELECT state, source FROM market_regime WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        return
    if str(row["state"]).upper() != "NORMAL":
        return
    if row["source"]:
        return
    n = conn.execute(
        "SELECT COUNT(*) FROM state_transitions WHERE entity_type = 'regime'"
    ).fetchone()[0]
    if int(n) != 0:
        return
    conn.execute("UPDATE market_regime SET state = 'UNKNOWN' WHERE id = 1")
    conn.commit()


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Additive migrations (backward compatible)."""
    cur = conn.execute("PRAGMA table_info(risk_state)")
    cols = {row[1] for row in cur.fetchall()}
    if "week_anchor_iso" not in cols:
        conn.execute("ALTER TABLE risk_state ADD COLUMN week_anchor_iso TEXT")
    if "week_realized_pnl" not in cols:
        conn.execute("ALTER TABLE risk_state ADD COLUMN week_realized_pnl REAL NOT NULL DEFAULT 0")
    if "config_version" not in cols:
        conn.execute("ALTER TABLE risk_state ADD COLUMN config_version INTEGER NOT NULL DEFAULT 1")
    if "day_anchor_iso" not in cols:
        conn.execute("ALTER TABLE risk_state ADD COLUMN day_anchor_iso TEXT")
    if "day_start_equity" not in cols:
        conn.execute("ALTER TABLE risk_state ADD COLUMN day_start_equity REAL")
    if "day_realized_pnl" not in cols:
        conn.execute("ALTER TABLE risk_state ADD COLUMN day_realized_pnl REAL NOT NULL DEFAULT 0")
    if "entries_paused_until" not in cols:
        conn.execute("ALTER TABLE risk_state ADD COLUMN entries_paused_until TEXT")
    if "consecutive_sl_losses" not in cols:
        conn.execute(
            "ALTER TABLE risk_state ADD COLUMN consecutive_sl_losses INTEGER NOT NULL DEFAULT 0"
        )
    cur = conn.execute("PRAGMA table_info(orders)")
    ocols = {row[1] for row in cur.fetchall()}
    if "qty_decimal" not in ocols:
        conn.execute("ALTER TABLE orders ADD COLUMN qty_decimal TEXT")
    if "price_decimal" not in ocols:
        conn.execute("ALTER TABLE orders ADD COLUMN price_decimal TEXT")
    cur = conn.execute("PRAGMA table_info(processed_signals)")
    pcols = {row[1] for row in cur.fetchall()}
    if "revision" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN revision INTEGER")
    if "protected_qty" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN protected_qty REAL")
    if "symbol" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN symbol TEXT")
    if "side" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN side TEXT")
    if "site_status" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN site_status TEXT")
        # Backfill from last_status so existing rows keep a coherent site view.
        conn.execute(
            "UPDATE processed_signals SET site_status = last_status "
            "WHERE site_status IS NULL AND last_status IS NOT NULL"
        )
    if "locally_closed" not in pcols:
        conn.execute(
            "ALTER TABLE processed_signals ADD COLUMN locally_closed INTEGER NOT NULL DEFAULT 0"
        )
    if "site_updated_at" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN site_updated_at TEXT")
    if "entry_expires_at" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN entry_expires_at TEXT")
    if "filled_at" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN filled_at TEXT")
    if "local_close_reason" not in pcols:
        conn.execute("ALTER TABLE processed_signals ADD COLUMN local_close_reason TEXT")
    cur = conn.execute("PRAGMA table_info(market_regime)")
    rcols = {row[1] for row in cur.fetchall()}
    for col in (
        "label_v1",
        "macro_state",
        "breadth_state",
        "highvol_dir",
        "candle_close_time",
        "as_of",
    ):
        if col not in rcols:
            conn.execute(f"ALTER TABLE market_regime ADD COLUMN {col} TEXT")
    cur = conn.execute("PRAGMA table_info(risk_audit)")
    acols = {row[1] for row in cur.fetchall()}
    for col in ("category", "actor", "source"):
        if col not in acols:
            conn.execute(f"ALTER TABLE risk_audit ADD COLUMN {col} TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_risk_audit_id ON risk_audit(id DESC)"
    )
    cur = conn.execute("PRAGMA table_info(mtb_feedback_outbox)")
    fcols = {row[1] for row in cur.fetchall()}
    if "execution_mode" not in fcols:
        conn.execute("ALTER TABLE mtb_feedback_outbox ADD COLUMN execution_mode TEXT")
    if "event_id" not in fcols:
        conn.execute("ALTER TABLE mtb_feedback_outbox ADD COLUMN event_id TEXT")
    if "attempts" not in fcols:
        conn.execute(
            "ALTER TABLE mtb_feedback_outbox ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
        )
    if "next_attempt_at" not in fcols:
        conn.execute("ALTER TABLE mtb_feedback_outbox ADD COLUMN next_attempt_at TEXT")
    if "last_error" not in fcols:
        conn.execute("ALTER TABLE mtb_feedback_outbox ADD COLUMN last_error TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_mtb_feedback_lifecycle "
        "ON mtb_feedback_outbox(status, event_type, id)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_mtb_feedback_event_id "
        "ON mtb_feedback_outbox(event_id) WHERE event_id IS NOT NULL"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS decision_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            correlation_id TEXT,
            signal_id TEXT,
            symbol TEXT,
            side TEXT,
            mode TEXT,
            outcome TEXT,
            reason TEXT,
            rejection_stage TEXT,
            policy_version INTEGER,
            cap_source TEXT,
            equity_usdt REAL,
            cap_pct REAL,
            budget_usdt REAL,
            open_risk_usdt REAL,
            pending_risk_usdt REAL,
            remaining_usdt REAL,
            requested_risk_usdt REAL,
            shortfall_usdt REAL,
            qty_before_rounding REAL,
            qty_after_rounding REAL,
            state_freshness TEXT,
            contributors_json TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_decision_snapshots_signal ON decision_snapshots(signal_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_decision_snapshots_created ON decision_snapshots(created_at DESC)"
    )
    conn.commit()


def update_order_status(conn: sqlite3.Connection, client_order_id: str, status: str) -> None:
    conn.execute(
        "UPDATE orders SET status = ?, updated_at = ? WHERE client_order_id = ?",
        (status, _utc_now_iso(), client_order_id),
    )
    conn.commit()


def record_emergency_trigger(
    conn: sqlite3.Connection, *, trigger_key: str, level: int, reason: str
) -> bool:
    """Return True if first firing of this trigger key."""
    init_schema(conn)
    try:
        conn.execute(
            "INSERT INTO emergency_triggers (trigger_key, level, reason, fired_at) VALUES (?, ?, ?, ?)",
            (trigger_key, level, reason, _utc_now_iso()),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def get_signal_revision(conn: sqlite3.Connection, signal_id: str) -> int | None:
    init_schema(conn)
    cur = conn.execute("SELECT revision FROM processed_signals WHERE id = ?", (signal_id,))
    row = cur.fetchone()
    if row is None or row["revision"] is None:
        return None
    return int(row["revision"])


def set_signal_revision(conn: sqlite3.Connection, signal_id: str, revision: int) -> None:
    init_schema(conn)
    conn.execute("UPDATE processed_signals SET revision = ? WHERE id = ?", (revision, signal_id))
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
    site_status: str | None = None
    locally_closed: bool = False
    site_updated_at: str | None = None
    entry_expires_at: str | None = None
    filled_at: str | None = None
    local_close_reason: str | None = None


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    init_schema(conn)
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    return str(row["value"]) if row["value"] is not None else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    init_schema(conn)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def get_processed(conn: sqlite3.Connection, signal_id: str) -> ProcessedSignalRow | None:
    cur = conn.execute(
        "SELECT id, first_seen_at, last_seen_at, last_status, raw_hash, "
        "skip_reason, skipped_raw_hash, site_status, locally_closed, site_updated_at, "
        "entry_expires_at, filled_at, local_close_reason "
        "FROM processed_signals WHERE id = ?",
        (signal_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    return ProcessedSignalRow(
        id=row["id"],
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        last_status=row["last_status"],
        raw_hash=row["raw_hash"],
        skip_reason=row["skip_reason"],
        skipped_raw_hash=row["skipped_raw_hash"],
        site_status=row["site_status"] if "site_status" in keys else row["last_status"],
        locally_closed=bool(int(row["locally_closed"] or 0)) if "locally_closed" in keys else False,
        site_updated_at=row["site_updated_at"] if "site_updated_at" in keys else None,
        entry_expires_at=row["entry_expires_at"] if "entry_expires_at" in keys else None,
        filled_at=row["filled_at"] if "filled_at" in keys else None,
        local_close_reason=row["local_close_reason"] if "local_close_reason" in keys else None,
    )


def upsert_processed(
    conn: sqlite3.Connection,
    *,
    signal_id: str,
    status: str | None,
    raw_hash: str,
    skip_reason: str | None = None,
    symbol: str | None = None,
    side: str | None = None,
    now_iso: str | None = None,
    clear_skip: bool = False,
    site_updated_at: str | None = None,
    display_status: str | None = None,
) -> tuple[bool, bool]:
    """Insert or update a processed signal.

    Returns ``(is_new, content_changed)``.

    ``status`` is always the site status from MTB and is stored in ``site_status``.
    Local closes never write ``site_status``. Change detection uses ``site_status``
    plus the meaningful payload hash so a real site transition still emits once
    even when we already closed locally.
    """
    now = now_iso or _utc_now_iso()
    existing = get_processed(conn, signal_id)
    if clear_skip:
        skip_reason = None
    site_status = status
    # Display column: locally closed trades must not look live, but site_status
    # keeps the true MTB value.
    if display_status is not None:
        last_status = display_status
    elif existing is not None and existing.locally_closed:
        last_status = existing.last_status or "closed"
    else:
        last_status = status
    if existing is None:
        conn.execute(
            """
            INSERT INTO processed_signals
                (id, first_seen_at, last_seen_at, last_status, raw_hash,
                 skip_reason, skipped_raw_hash, symbol, side, site_status,
                 locally_closed, site_updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                signal_id,
                now,
                now,
                last_status,
                raw_hash,
                skip_reason,
                raw_hash if skip_reason else None,
                symbol,
                side,
                site_status,
                site_updated_at,
            ),
        )
        conn.commit()
        return True, True

    prev_site = existing.site_status if existing.site_status is not None else existing.last_status
    site_changed = str(prev_site or "") != str(site_status or "")
    content_changed = existing.raw_hash != raw_hash or site_changed
    new_skip = skip_reason
    new_skipped_hash = existing.skipped_raw_hash
    if clear_skip:
        new_skip = None
        new_skipped_hash = None
    elif skip_reason:
        new_skipped_hash = raw_hash
    elif content_changed:
        # Payload / site status changed: clear previous skip so filters re-run.
        new_skip = None
        new_skipped_hash = None
    else:
        new_skip = existing.skip_reason

    skip_changed = new_skip != existing.skip_reason
    live = ("", "open", "partial", "new", "created", "unknown")
    site_live = str(site_status or "").lower() in live
    # Locally closed + site still live: refresh site_status/hash without feed bump
    # or SignalUpdated (panel must not look live / jump to top).
    soft_local = bool(existing.locally_closed and site_live and not skip_changed)
    quiet = (not content_changed and not skip_changed) or soft_local
    if quiet:
        # Same site state + hash (or soft local refresh): do not bump last_seen_at.
        sets = [
            "raw_hash = ?",
            "skip_reason = ?",
            "skipped_raw_hash = ?",
            "site_status = ?",
        ]
        params: list[Any] = [raw_hash, new_skip, new_skipped_hash, site_status]
        if site_updated_at is not None:
            sets.append("site_updated_at = ?")
            params.append(site_updated_at)
        if symbol is not None:
            sets.append("symbol = ?")
            params.append(symbol)
        if side is not None:
            sets.append("side = ?")
            params.append(side)
        params.append(signal_id)
        conn.execute(
            f"UPDATE processed_signals SET {', '.join(sets)} WHERE id = ?",
            tuple(params),
        )
        conn.commit()
        return False, False

    sets = [
        "last_seen_at = ?",
        "last_status = ?",
        "site_status = ?",
        "raw_hash = ?",
        "skip_reason = ?",
        "skipped_raw_hash = ?",
    ]
    params = [now, last_status, site_status, raw_hash, new_skip, new_skipped_hash]
    if site_updated_at is not None:
        sets.append("site_updated_at = ?")
        params.append(site_updated_at)
    if symbol is not None:
        sets.append("symbol = ?")
        params.append(symbol)
    if side is not None:
        sets.append("side = ?")
        params.append(side)
    params.append(signal_id)
    conn.execute(
        f"UPDATE processed_signals SET {', '.join(sets)} WHERE id = ?",
        tuple(params),
    )
    conn.commit()
    return False, content_changed


def should_skip_unchanged(
    conn: sqlite3.Connection, signal_id: str, raw_hash: str
) -> str | None:
    """If previously skipped with the same payload hash, return the reason.

    Transient execution failures are not sticky: the same payload may be
    retried once the block (reconcile, pause, process state) clears.
    """
    from signalpilot.execution.entry_reasons import is_transient_entry_reason

    existing = get_processed(conn, signal_id)
    if existing is None:
        return None
    if existing.skip_reason and existing.skipped_raw_hash == raw_hash:
        if is_transient_entry_reason(existing.skip_reason):
            return None
        from signalpilot.execution.entry_retry import recheck_policy

        # Price / balance blocks are re-checked on a paced schedule (poller gate).
        if recheck_policy(existing.skip_reason) is not None:
            return None
        return existing.skip_reason
    return None


def list_open_ids(conn: sqlite3.Connection) -> set[str]:
    """IDs last marked open on the site (best-effort for disappearance detection)."""
    cur = conn.execute(
        """
        SELECT id FROM processed_signals
        WHERE COALESCE(site_status, last_status) IN ('open', 'partial')
        """
    )
    return {row["id"] for row in cur.fetchall()}


def max_site_updated_at(conn: sqlite3.Connection) -> str | None:
    """Newest site ``updated_at`` stored on processed rows (ISO), if any."""
    cur = conn.execute(
        "SELECT MAX(site_updated_at) AS m FROM processed_signals "
        "WHERE site_updated_at IS NOT NULL AND TRIM(site_updated_at) != ''"
    )
    row = cur.fetchone()
    if row is None or row["m"] is None:
        return None
    return str(row["m"])


def mark_signal_locally_closed(
    conn: sqlite3.Connection, signal_id: str, *, now_iso: str | None = None
) -> None:
    """Record that we closed this trade locally. Does not invent a site close.

    Sets ``locally_closed`` and display ``last_status='closed'`` so the panel
    does not keep showing a still-open site row as live. Never writes
    ``site_status`` — a later MTB close must still be detectable.
    """
    now = now_iso or _utc_now_iso()
    conn.execute(
        """
        UPDATE processed_signals
        SET locally_closed = 1,
            last_status = 'closed',
            last_seen_at = ?
        WHERE id = ?
        """,
        (now, signal_id),
    )
    conn.commit()


def get_processed_entry_expires_at(conn: sqlite3.Connection, signal_id: str) -> str | None:
    init_schema(conn)
    row = conn.execute(
        "SELECT entry_expires_at FROM processed_signals WHERE id = ?",
        (signal_id,),
    ).fetchone()
    if row is None or row["entry_expires_at"] in (None, ""):
        return None
    return str(row["entry_expires_at"])


def set_processed_entry_expires_at(
    conn: sqlite3.Connection, signal_id: str, expires_at: str | None
) -> None:
    """Persist the entry deadline so restarts/retries still see Studio 4/6/12h."""
    if not signal_id or not expires_at:
        return
    init_schema(conn)
    conn.execute(
        "UPDATE processed_signals SET entry_expires_at = ? WHERE id = ?",
        (expires_at, signal_id),
    )
    conn.commit()


def mark_signal_filled(
    conn: sqlite3.Connection, signal_id: str, *, filled_at: str | None = None
) -> None:
    init_schema(conn)
    stamp = filled_at or _utc_now_iso()
    conn.execute(
        "UPDATE processed_signals SET filled_at = COALESCE(filled_at, ?) WHERE id = ?",
        (stamp, signal_id),
    )
    conn.commit()


def mark_entry_expired_unfilled(
    conn: sqlite3.Connection, signal_id: str, *, now_iso: str | None = None
) -> None:
    """Unfilled entry window ended. Local terminal state is expired, never a scored close."""
    now = now_iso or _utc_now_iso()
    init_schema(conn)
    conn.execute(
        """
        UPDATE processed_signals
        SET locally_closed = 1,
            last_status = 'expired',
            local_close_reason = 'entry_expired',
            last_seen_at = ?
        WHERE id = ?
        """,
        (now, signal_id),
    )
    conn.commit()


def mark_inferred_closed(
    conn: sqlite3.Connection, signal_id: str, *, now_iso: str | None = None
) -> None:
    now = now_iso or _utc_now_iso()
    conn.execute(
        """
        UPDATE processed_signals
        SET last_seen_at = ?, last_status = 'closed', site_status = 'closed'
        WHERE id = ?
        """,
        (now, signal_id),
    )
    conn.commit()


def fetch_all_processed(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT id, first_seen_at, last_seen_at, last_status, raw_hash, "
        "skip_reason, skipped_raw_hash, site_status, locally_closed, site_updated_at "
        "FROM processed_signals ORDER BY last_seen_at DESC"
    )
    return [dict(row) for row in cur.fetchall()]


def count_state_transitions(conn: sqlite3.Connection) -> int:
    init_schema(conn)
    row = conn.execute("SELECT COUNT(*) AS n FROM state_transitions").fetchone()
    return int(row["n"] if row else 0)


def list_state_transitions(
    conn: sqlite3.Connection, *, limit: int, offset: int
) -> list[dict[str, Any]]:
    init_schema(conn)
    cur = conn.execute(
        """
        SELECT entity_type, entity_id, from_state, to_state, detail, created_at
        FROM state_transitions
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    )
    return [dict(r) for r in cur.fetchall()]


def count_processed_signals(conn: sqlite3.Connection) -> int:
    init_schema(conn)
    row = conn.execute("SELECT COUNT(*) AS n FROM processed_signals").fetchone()
    return int(row["n"] if row else 0)


_SIGNAL_FEED_FROM = """
        FROM processed_signals ps
        LEFT JOIN positions pos ON pos.signal_id = ps.id
"""


def fetch_signal_feed_rows(
    conn: sqlite3.Connection, *, limit: int = 50, offset: int = 0
) -> list[dict[str, Any]]:
    """Recent processed signals enriched with queue, position, order, and DLQ hints."""
    init_schema(conn)
    cur = conn.execute(
        f"""
        SELECT
            ps.id AS signal_id,
            ps.last_status,
            ps.site_status,
            ps.locally_closed,
            ps.entry_expires_at,
            ps.filled_at,
            ps.local_close_reason,
            ps.skip_reason,
            ps.symbol,
            ps.side,
            ps.first_seen_at,
            ps.last_seen_at,
            (
                SELECT payload_json FROM signal_queue q
                WHERE q.signal_id = ps.id ORDER BY q.id DESC LIMIT 1
            ) AS payload_json,
            (
                SELECT status FROM signal_queue q
                WHERE q.signal_id = ps.id ORDER BY q.id DESC LIMIT 1
            ) AS queue_status,
            pos.symbol AS pos_symbol,
            pos.side AS pos_side,
            pos.status AS pos_status,
            (
                SELECT error_reason FROM signal_dlq d
                WHERE d.signal_id = ps.id ORDER BY d.id DESC LIMIT 1
            ) AS dlq_reason,
            (
                SELECT payload_json FROM signal_dlq d
                WHERE d.signal_id = ps.id ORDER BY d.id DESC LIMIT 1
            ) AS dlq_payload_json,
            (
                SELECT ord.status FROM orders ord
                LEFT JOIN positions opos ON opos.signal_id = ord.signal_id
                WHERE ord.signal_id = ps.id
                ORDER BY
                    CASE WHEN LOWER(COALESCE(opos.status, '')) != 'open'
                         AND LOWER(COALESCE(ord.leg, '')) != 'entry'
                         AND LOWER(COALESCE(ord.leg, '')) NOT LIKE 'entry%'
                         THEN 1 ELSE 0 END,
                    CASE WHEN LOWER(ord.status) IN ('filled', 'closed') THEN 0 ELSE 1 END,
                    ord.updated_at DESC, ord.client_order_id DESC
                LIMIT 1
            ) AS order_status,
            (
                SELECT ord.symbol FROM orders ord
                LEFT JOIN positions opos ON opos.signal_id = ord.signal_id
                WHERE ord.signal_id = ps.id
                ORDER BY
                    CASE WHEN LOWER(COALESCE(opos.status, '')) != 'open'
                         AND LOWER(COALESCE(ord.leg, '')) != 'entry'
                         AND LOWER(COALESCE(ord.leg, '')) NOT LIKE 'entry%'
                         THEN 1 ELSE 0 END,
                    CASE WHEN LOWER(ord.status) IN ('filled', 'closed') THEN 0 ELSE 1 END,
                    ord.updated_at DESC, ord.client_order_id DESC
                LIMIT 1
            ) AS order_symbol,
            (
                SELECT ord.side FROM orders ord
                LEFT JOIN positions opos ON opos.signal_id = ord.signal_id
                WHERE ord.signal_id = ps.id
                ORDER BY
                    CASE WHEN LOWER(COALESCE(opos.status, '')) != 'open'
                         AND LOWER(COALESCE(ord.leg, '')) != 'entry'
                         AND LOWER(COALESCE(ord.leg, '')) NOT LIKE 'entry%'
                         THEN 1 ELSE 0 END,
                    CASE WHEN LOWER(ord.status) IN ('filled', 'closed') THEN 0 ELSE 1 END,
                    ord.updated_at DESC, ord.client_order_id DESC
                LIMIT 1
            ) AS order_side,
            pos.qty AS pos_qty,
            pos.entry_price AS pos_entry_price,
            (
                SELECT ord.qty FROM orders ord
                LEFT JOIN positions opos ON opos.signal_id = ord.signal_id
                WHERE ord.signal_id = ps.id
                ORDER BY
                    CASE WHEN LOWER(COALESCE(opos.status, '')) != 'open'
                         AND LOWER(COALESCE(ord.leg, '')) != 'entry'
                         AND LOWER(COALESCE(ord.leg, '')) NOT LIKE 'entry%'
                         THEN 1 ELSE 0 END,
                    CASE WHEN LOWER(ord.status) IN ('filled', 'closed') THEN 0 ELSE 1 END,
                    ord.updated_at DESC, ord.client_order_id DESC
                LIMIT 1
            ) AS order_qty,
            (
                SELECT ord.filled FROM orders ord
                LEFT JOIN positions opos ON opos.signal_id = ord.signal_id
                WHERE ord.signal_id = ps.id
                ORDER BY
                    CASE WHEN LOWER(COALESCE(opos.status, '')) != 'open'
                         AND LOWER(COALESCE(ord.leg, '')) != 'entry'
                         AND LOWER(COALESCE(ord.leg, '')) NOT LIKE 'entry%'
                         THEN 1 ELSE 0 END,
                    CASE WHEN LOWER(ord.status) IN ('filled', 'closed') THEN 0 ELSE 1 END,
                    ord.updated_at DESC, ord.client_order_id DESC
                LIMIT 1
            ) AS order_filled
        {_SIGNAL_FEED_FROM}
        ORDER BY ps.last_seen_at DESC
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    )
    return [dict(row) for row in cur.fetchall()]


_SIGNAL_OUTCOME_CASE = """
    CASE
        WHEN LOWER(COALESCE(ps.local_close_reason, '')) = 'entry_expired'
             AND (ps.filled_at IS NULL OR TRIM(ps.filled_at) = '') THEN 'skipped'
        WHEN LOWER(COALESCE(pos.status, '')) IN ('closed') THEN 'closed'
        WHEN COALESCE(ps.locally_closed, 0) != 0 THEN 'closed'
        WHEN ps.skip_reason IS NOT NULL AND TRIM(ps.skip_reason) != '' THEN 'skipped'
        WHEN LOWER(COALESCE(ps.site_status, ps.last_status, ''))
            IN ('closed', 'cancelled', 'expired') THEN
            CASE
                WHEN LOWER(COALESCE(pos.status, '')) = 'open'
                     OR latest_order.status IN ('filled', 'partially_filled', 'open')
                THEN 'entered'
                ELSE 'closed'
            END
        WHEN LOWER(COALESCE(ps.last_status, '')) IN ('closed', 'cancelled', 'expired') THEN
            CASE
                WHEN LOWER(COALESCE(pos.status, '')) = 'open'
                     OR latest_order.status IN ('filled', 'partially_filled', 'open')
                THEN 'entered'
                ELSE 'closed'
            END
        WHEN latest_dlq.error_reason IS NOT NULL
             AND TRIM(latest_dlq.error_reason) != '' THEN 'skipped'
        WHEN LOWER(COALESCE(pos.status, '')) = 'open' THEN 'entered'
        WHEN latest_order.status IN ('filled', 'partially_filled', 'open') THEN 'entered'
        WHEN latest_queue.status IN ('pending', 'processing') THEN 'pending'
        WHEN latest_queue.status = 'done'
             AND (ps.skip_reason IS NULL OR TRIM(ps.skip_reason) = '') THEN 'entered'
        WHEN latest_queue.status = 'expired' THEN 'skipped'
        ELSE 'pending'
    END
"""


def count_signal_feed_outcomes(conn: sqlite3.Connection) -> dict[str, int]:
    """Outcome tallies matching classify_outcome() over all processed signals."""
    init_schema(conn)
    sql = f"""
        SELECT outcome, COUNT(*) AS n FROM (
            SELECT {_SIGNAL_OUTCOME_CASE} AS outcome
            FROM processed_signals ps
            LEFT JOIN positions pos ON pos.signal_id = ps.id
            LEFT JOIN (
                SELECT signal_id, status,
                       ROW_NUMBER() OVER (PARTITION BY signal_id ORDER BY id DESC) AS rn
                FROM signal_queue
            ) latest_queue ON latest_queue.signal_id = ps.id AND latest_queue.rn = 1
            LEFT JOIN (
                SELECT signal_id, error_reason,
                       ROW_NUMBER() OVER (PARTITION BY signal_id ORDER BY id DESC) AS rn
                FROM signal_dlq
            ) latest_dlq ON latest_dlq.signal_id = ps.id AND latest_dlq.rn = 1
            LEFT JOIN (
                SELECT o.signal_id, o.status,
                       ROW_NUMBER() OVER (
                           PARTITION BY o.signal_id
                           ORDER BY
                               CASE WHEN LOWER(COALESCE(p.status, '')) != 'open'
                                    AND LOWER(COALESCE(o.leg, '')) != 'entry'
                                    AND LOWER(COALESCE(o.leg, '')) NOT LIKE 'entry%'
                                    THEN 1 ELSE 0 END,
                               CASE WHEN LOWER(o.status) IN ('filled', 'closed') THEN 0 ELSE 1 END,
                               o.updated_at DESC, o.client_order_id DESC
                       ) AS rn
                FROM orders o
                LEFT JOIN positions p ON p.signal_id = o.signal_id
            ) latest_order ON latest_order.signal_id = ps.id AND latest_order.rn = 1
        ) grouped
        GROUP BY outcome
    """
    cur = conn.execute(sql)
    counts = {str(r["outcome"]): int(r["n"]) for r in cur.fetchall()}
    total = sum(counts.values())
    counts.setdefault("entered", 0)
    counts.setdefault("skipped", 0)
    counts.setdefault("pending", 0)
    counts.setdefault("closed", 0)
    counts["all"] = total
    return counts


# -- risk state -----------------------------------------------------------------


@dataclass
class PersistedRiskState:
    killed: bool = False
    reason: str | None = None
    equity_high_water: float | None = None
    session_realized_pnl: float = 0.0
    week_anchor_iso: str | None = None
    week_realized_pnl: float = 0.0
    config_version: int = 1
    day_anchor_iso: str | None = None
    day_start_equity: float | None = None
    day_realized_pnl: float = 0.0
    entries_paused_until: str | None = None
    consecutive_sl_losses: int = 0


def load_risk_state(conn: sqlite3.Connection) -> PersistedRiskState:
    init_schema(conn)
    cur = conn.execute(
        "SELECT killed, reason, equity_high_water, session_realized_pnl, "
        "week_anchor_iso, week_realized_pnl, config_version, "
        "day_anchor_iso, day_start_equity, day_realized_pnl, "
        "entries_paused_until, consecutive_sl_losses "
        "FROM risk_state WHERE id = 1"
    )
    row = cur.fetchone()
    if row is None:
        return PersistedRiskState()
    keys = row.keys()
    return PersistedRiskState(
        killed=bool(row["killed"]),
        reason=row["reason"],
        equity_high_water=row["equity_high_water"],
        session_realized_pnl=float(row["session_realized_pnl"] or 0.0),
        week_anchor_iso=row["week_anchor_iso"] if "week_anchor_iso" in keys else None,
        week_realized_pnl=float(row["week_realized_pnl"] or 0.0)
        if "week_realized_pnl" in keys
        else 0.0,
        config_version=int(row["config_version"] or 1) if "config_version" in keys else 1,
        day_anchor_iso=row["day_anchor_iso"] if "day_anchor_iso" in keys else None,
        day_start_equity=float(row["day_start_equity"])
        if "day_start_equity" in keys and row["day_start_equity"] is not None
        else None,
        day_realized_pnl=float(row["day_realized_pnl"] or 0.0)
        if "day_realized_pnl" in keys
        else 0.0,
        entries_paused_until=row["entries_paused_until"]
        if "entries_paused_until" in keys
        else None,
        consecutive_sl_losses=int(row["consecutive_sl_losses"] or 0)
        if "consecutive_sl_losses" in keys
        else 0,
    )


def save_risk_state(conn: sqlite3.Connection, state: PersistedRiskState) -> None:
    init_schema(conn)
    conn.execute(
        """
        UPDATE risk_state
        SET killed = ?, reason = ?, equity_high_water = ?,
            session_realized_pnl = ?, week_anchor_iso = ?, week_realized_pnl = ?,
            config_version = ?, day_anchor_iso = ?, day_start_equity = ?,
            day_realized_pnl = ?, entries_paused_until = ?,
            consecutive_sl_losses = ?, updated_at = ?
        WHERE id = 1
        """,
        (
            1 if state.killed else 0,
            state.reason,
            state.equity_high_water,
            state.session_realized_pnl,
            state.week_anchor_iso,
            state.week_realized_pnl,
            state.config_version,
            state.day_anchor_iso,
            state.day_start_equity,
            state.day_realized_pnl,
            state.entries_paused_until,
            int(state.consecutive_sl_losses),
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
    qty_decimal: str | None = None,
    price_decimal: str | None = None,
) -> None:
    now = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO orders (
            client_order_id, exchange_order_id, signal_id, leg, symbol, side,
            status, qty, filled, price, qty_decimal, price_decimal,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(client_order_id) DO UPDATE SET
            exchange_order_id=excluded.exchange_order_id,
            status=excluded.status,
            filled=excluded.filled,
            price=excluded.price,
            qty_decimal=excluded.qty_decimal,
            price_decimal=excluded.price_decimal,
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
            qty_decimal,
            price_decimal,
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


def list_inflight_orders(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Open, submitting, and unknown orders that still reserve risk until reconcile."""
    cur = conn.execute(
        "SELECT * FROM orders WHERE status IN "
        "('open', 'partial', 'new', 'created', 'submitting', 'unknown')"
    )
    return [dict(r) for r in cur.fetchall()]


def list_positions_by_signal(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    cur = conn.execute("SELECT * FROM positions")
    return {str(row["signal_id"]): dict(row) for row in cur.fetchall()}


def mark_signal_protective_orders_closed(conn: sqlite3.Connection, signal_id: str) -> int:
    """Mark open SL/TP rows cancelled when the trade is flat (local bookkeeping only)."""
    from signalpilot.execution.near_entry import is_stop_or_tp_leg

    updated = 0
    for row in list_open_orders(conn):
        if str(row.get("signal_id") or "") != signal_id:
            continue
        if not is_stop_or_tp_leg(row.get("leg")):
            continue
        upsert_order(
            conn,
            client_order_id=str(row["client_order_id"]),
            exchange_order_id=row.get("exchange_order_id"),
            signal_id=signal_id,
            leg=row.get("leg"),
            symbol=row.get("symbol"),
            side=row.get("side"),
            status="cancelled",
            qty=row.get("qty"),
            filled=row.get("filled"),
            price=row.get("price"),
            qty_decimal=row.get("qty_decimal"),
            price_decimal=row.get("price_decimal"),
        )
        updated += 1
    return updated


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


# Position rows are "open" while the trade is live. Older guardian code wrote the
# PositionState enum values (UNPROTECTED/PROTECTED) here, which made live trades
# disappear from every "open positions" query; treat those as open too.
OPEN_POSITION_STATUSES = ("open", "unprotected", "protected", "partially_closed")


def is_position_open(pos: dict[str, Any] | None) -> bool:
    if not pos:
        return False
    status = str(pos.get("status") or "").lower()
    return status in OPEN_POSITION_STATUSES and float(pos.get("qty") or 0.0) > 0


def list_open_positions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    placeholders = ",".join("?" for _ in OPEN_POSITION_STATUSES)
    cur = conn.execute(
        f"SELECT * FROM positions WHERE LOWER(status) IN ({placeholders})",
        OPEN_POSITION_STATUSES,
    )
    return [dict(r) for r in cur.fetchall()]


def normalize_legacy_position_statuses(conn: sqlite3.Connection) -> int:
    """Rewrite legacy enum statuses on live rows back to 'open' (has_stop keeps protection)."""
    cur = conn.execute(
        "UPDATE positions SET status = 'open' "
        "WHERE LOWER(status) IN ('unprotected', 'protected', 'partially_closed') AND qty > 0"
    )
    conn.commit()
    return int(cur.rowcount or 0)


def list_orders_with_status(conn: sqlite3.Connection, status: str) -> list[dict[str, Any]]:
    cur = conn.execute("SELECT * FROM orders WHERE status = ?", (status,))
    return [dict(r) for r in cur.fetchall()]


def latest_order_transition_details_batch(
    conn: sqlite3.Connection, client_order_ids: list[str]
) -> dict[str, str]:
    """Latest transition detail per client order id (one query, no N+1)."""
    if not client_order_ids:
        return {}
    placeholders = ",".join("?" * len(client_order_ids))
    cur = conn.execute(
        f"""
        SELECT entity_id, detail FROM state_transitions
        WHERE entity_type = 'order' AND entity_id IN ({placeholders})
        ORDER BY created_at DESC, rowid DESC
        """,
        tuple(client_order_ids),
    )
    out: dict[str, str] = {}
    for row in cur.fetchall():
        cid = str(row["entity_id"])
        if cid in out:
            continue
        detail = row["detail"]
        text = str(detail).strip() if detail is not None else ""
        if text:
            out[cid] = text
    return out


def latest_order_transition_detail(conn: sqlite3.Connection, client_order_id: str) -> str | None:
    """Most recent state-transition detail for one order, if any was stored."""
    cur = conn.execute(
        """
        SELECT detail FROM state_transitions
        WHERE entity_type = 'order' AND entity_id = ?
        ORDER BY created_at DESC, rowid DESC
        LIMIT 1
        """,
        (client_order_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    detail = row["detail"] if isinstance(row, sqlite3.Row) else row[0]
    text = str(detail).strip() if detail is not None else ""
    return text or None


# -- signal queue / DLQ ---------------------------------------------------------


def enqueue_signal(
    conn: sqlite3.Connection,
    *,
    signal_id: str,
    idempotency_key: str,
    payload_json: str,
    priority: int = 0,
    expires_at: str | None = None,
) -> tuple[bool, int | None]:
    """Insert if new idempotency key. Returns (is_new, row_id)."""
    init_schema(conn)
    now = _utc_now_iso()
    try:
        conn.execute(
            """
            INSERT INTO signal_queue (
                signal_id, idempotency_key, payload_json, priority, status,
                expires_at, received_at, updated_at
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (signal_id, idempotency_key, payload_json, priority, expires_at, now, now),
        )
        conn.commit()
        row_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        return True, int(row_id)
    except sqlite3.IntegrityError:
        return False, None


def reopen_rejected_queue_row(
    conn: sqlite3.Connection, *, idempotency_key: str, payload_json: str
) -> int:
    """Move a rejected row back to pending for a re-check (never touches done rows)."""
    cur = conn.execute(
        "UPDATE signal_queue SET status = 'pending', payload_json = ?, updated_at = ? "
        "WHERE idempotency_key = ? AND status = 'rejected'",
        (payload_json, _utc_now_iso(), idempotency_key),
    )
    conn.commit()
    return int(cur.rowcount)


def latest_signal_payload(conn: sqlite3.Connection, signal_id: str) -> str | None:
    """Most recent normalized-signal JSON queued for ``signal_id`` (None if never queued)."""
    init_schema(conn)
    row = conn.execute(
        "SELECT payload_json FROM signal_queue WHERE signal_id = ? ORDER BY id DESC LIMIT 1",
        (signal_id,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def ensure_signal_payload(conn: sqlite3.Connection, signal: Any) -> None:
    """Retain normalized JSON for late-fill protection when entry bypassed the poller queue.

    Reconciler re-entry calls ``handle_signal_opened`` directly; without this row,
    ``protect_entry_fill`` cannot load SL/TP after a resting limit fills.
    """
    init_schema(conn)
    deadline = getattr(signal, "entry_expires_at", None) or getattr(signal, "expires_at", None)
    iso = None
    if deadline is not None:
        iso = deadline.isoformat() if hasattr(deadline, "isoformat") else str(deadline)
        set_processed_entry_expires_at(conn, signal.id, iso)
    if latest_signal_payload(conn, signal.id):
        if iso:
            conn.execute(
                "UPDATE signal_queue SET expires_at = COALESCE(expires_at, ?) WHERE signal_id = ?",
                (iso, signal.id),
            )
            conn.commit()
        return
    from signalpilot.signals.gateway import idempotency_key_for

    now = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO signal_queue (
            signal_id, idempotency_key, payload_json, priority, status,
            expires_at, received_at, updated_at
        ) VALUES (?, ?, ?, 0, 'done', NULL, ?, ?)
        """,
        (
            signal.id,
            idempotency_key_for(signal),
            signal.model_dump_json(),
            now,
            now,
        ),
    )
    conn.commit()
    deadline = getattr(signal, "entry_expires_at", None) or getattr(signal, "expires_at", None)
    if deadline is not None:
        iso = deadline.isoformat() if hasattr(deadline, "isoformat") else str(deadline)
        conn.execute(
            "UPDATE signal_queue SET expires_at = ? WHERE signal_id = ? AND expires_at IS NULL",
            (iso, signal.id),
        )
        set_processed_entry_expires_at(conn, signal.id, iso)


def claim_next_queue_row(conn: sqlite3.Connection) -> dict[str, Any] | None:
    init_schema(conn)
    now = _utc_now_iso()
    cur = conn.execute(
        """
        SELECT id, signal_id, idempotency_key, payload_json, priority, attempts, expires_at
        FROM signal_queue
        WHERE status = 'pending'
          AND (expires_at IS NULL OR expires_at > ?)
        ORDER BY priority DESC, id ASC
        LIMIT 1
        """,
        (now,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    claimed = conn.execute(
        "UPDATE signal_queue SET status = 'processing', updated_at = ?, attempts = attempts + 1 "
        "WHERE id = ? AND status = 'pending'",
        (now, row["id"]),
    )
    conn.commit()
    if claimed.rowcount != 1:
        # Another worker claimed it between SELECT and UPDATE; never run it twice.
        return None
    return dict(row)


def complete_queue_row(conn: sqlite3.Connection, row_id: int, *, status: str = "done") -> None:
    conn.execute(
        "UPDATE signal_queue SET status = ?, updated_at = ? WHERE id = ?",
        (status, _utc_now_iso(), row_id),
    )
    conn.commit()


def complete_queue_for_signal(
    conn: sqlite3.Connection, signal_id: str, *, status: str = "done"
) -> int:
    """Mark pending/processing queue rows for ``signal_id``. Returns rows updated."""
    cur = conn.execute(
        "UPDATE signal_queue SET status = ?, updated_at = ? "
        "WHERE signal_id = ? AND status IN ('pending', 'processing')",
        (status, _utc_now_iso(), signal_id),
    )
    conn.commit()
    return int(cur.rowcount)


def move_queue_to_dlq(
    conn: sqlite3.Connection,
    *,
    signal_id: str,
    idempotency_key: str,
    payload_json: str,
    error_reason: str,
    attempts: int,
) -> None:
    now = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO signal_dlq (signal_id, idempotency_key, payload_json, error_reason, attempts, moved_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (signal_id, idempotency_key, payload_json, error_reason, attempts, now),
    )
    conn.execute(
        "UPDATE signal_queue SET status = 'dlq', updated_at = ? WHERE idempotency_key = ?",
        (now, idempotency_key),
    )
    conn.commit()


def mark_queue_expired(conn: sqlite3.Connection) -> int:
    now = _utc_now_iso()
    cur = conn.execute(
        "UPDATE signal_queue SET status = 'expired', updated_at = ? "
        "WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at <= ?",
        (now, now),
    )
    conn.commit()
    return int(cur.rowcount)


# -- webhook replay -------------------------------------------------------------


def record_webhook_delivery(conn: sqlite3.Connection, delivery_id: str) -> bool:
    """Return True if first time seeing this delivery id."""
    init_schema(conn)
    try:
        conn.execute(
            "INSERT INTO webhook_replay (delivery_id, seen_at) VALUES (?, ?)",
            (delivery_id, _utc_now_iso()),
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


# -- audit / transitions --------------------------------------------------------


def append_risk_audit(
    conn: sqlite3.Connection,
    *,
    action: str,
    detail: str | None = None,
    config_version: int | None = None,
) -> None:
    init_schema(conn)
    conn.execute(
        "INSERT INTO risk_audit (action, detail, config_version, created_at) VALUES (?, ?, ?, ?)",
        (action, detail, config_version, _utc_now_iso()),
    )
    conn.commit()


def append_state_transition(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: str,
    from_state: str | None,
    to_state: str,
    detail: str | None = None,
) -> None:
    init_schema(conn)
    conn.execute(
        """
        INSERT INTO state_transitions (entity_type, entity_id, from_state, to_state, detail, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (entity_type, entity_id, from_state, to_state, detail, _utc_now_iso()),
    )
    conn.commit()


# -- market regime / emergency --------------------------------------------------


@dataclass(frozen=True)
class PersistedRegime:
    state: str = "UNKNOWN"
    source: str | None = None
    revision: int | None = None
    confidence: float | None = None
    expires_at: str | None = None
    received_at: str = ""
    label_v1: str | None = None
    macro_state: str | None = None
    breadth_state: str | None = None
    highvol_dir: str | None = None
    candle_close_time: str | None = None
    as_of: str | None = None


def load_market_regime(conn: sqlite3.Connection) -> PersistedRegime:
    init_schema(conn)
    cur = conn.execute(
        "SELECT state, source, revision, confidence, expires_at, received_at, "
        "label_v1, macro_state, breadth_state, highvol_dir, candle_close_time, as_of "
        "FROM market_regime WHERE id = 1"
    )
    row = cur.fetchone()
    if row is None:
        return PersistedRegime(received_at=_utc_now_iso())
    return PersistedRegime(
        state=str(row["state"]),
        source=row["source"],
        revision=row["revision"],
        confidence=row["confidence"],
        expires_at=row["expires_at"],
        received_at=str(row["received_at"]),
        label_v1=row["label_v1"],
        macro_state=row["macro_state"],
        breadth_state=row["breadth_state"],
        highvol_dir=row["highvol_dir"],
        candle_close_time=row["candle_close_time"],
        as_of=row["as_of"],
    )


def save_market_regime(conn: sqlite3.Connection, regime: PersistedRegime) -> None:
    init_schema(conn)
    conn.execute(
        """
        UPDATE market_regime
        SET state = ?, source = ?, revision = ?, confidence = ?, expires_at = ?, received_at = ?,
            label_v1 = ?, macro_state = ?, breadth_state = ?, highvol_dir = ?,
            candle_close_time = ?, as_of = ?
        WHERE id = 1
        """,
        (
            regime.state,
            regime.source,
            regime.revision,
            regime.confidence,
            regime.expires_at,
            regime.received_at or _utc_now_iso(),
            regime.label_v1,
            regime.macro_state,
            regime.breadth_state,
            regime.highvol_dir,
            regime.candle_close_time,
            regime.as_of,
        ),
    )
    conn.commit()


@dataclass(frozen=True)
class PersistedEmergency:
    level: int = 0
    reason: str | None = None
    detail: str | None = None


def load_emergency(conn: sqlite3.Connection) -> PersistedEmergency:
    init_schema(conn)
    cur = conn.execute("SELECT level, reason, detail FROM emergency_state WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        return PersistedEmergency()
    return PersistedEmergency(level=int(row["level"]), reason=row["reason"], detail=row["detail"])


def save_emergency(conn: sqlite3.Connection, state: PersistedEmergency) -> None:
    init_schema(conn)
    conn.execute(
        "UPDATE emergency_state SET level = ?, reason = ?, detail = ?, updated_at = ? WHERE id = 1",
        (state.level, state.reason, state.detail, _utc_now_iso()),
    )
    conn.commit()


# -- MTB feedback outbox --------------------------------------------------------


LIFECYCLE_FEEDBACK_EVENTS = ("ORDER_FILLED", "ENTRY_EXPIRED")


def enqueue_feedback(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    payload_json: str,
    execution_mode: str | None = None,
    event_id: str | None = None,
) -> int:
    init_schema(conn)
    if event_id:
        existing = conn.execute(
            "SELECT id FROM mtb_feedback_outbox WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing is not None:
            return int(existing[0])
    now = _utc_now_iso()
    try:
        conn.execute(
            """
            INSERT INTO mtb_feedback_outbox (
                event_type, payload_json, status, created_at, execution_mode, event_id
            )
            VALUES (?, ?, 'pending', ?, ?, ?)
            """,
            (event_type, payload_json, now, execution_mode, event_id),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        if event_id:
            existing = conn.execute(
                "SELECT id FROM mtb_feedback_outbox WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing is not None:
                return int(existing[0])
        raise
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def list_pending_feedback(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT id, event_type, payload_json, created_at FROM mtb_feedback_outbox "
        "WHERE status = 'pending' ORDER BY id ASC LIMIT ?",
        (limit,),
    )
    return [dict(r) for r in cur.fetchall()]


def list_pending_lifecycle_feedback(
    conn: sqlite3.Connection,
    *,
    limit: int = 100,
    now_iso: str | None = None,
    live_only: bool = True,
) -> list[dict[str, Any]]:
    """Pending ORDER_FILLED / ENTRY_EXPIRED rows. Filter in SQL before LIMIT."""
    init_schema(conn)
    now = now_iso or _utc_now_iso()
    placeholders = ",".join("?" for _ in LIFECYCLE_FEEDBACK_EVENTS)
    sql = (
        "SELECT id, event_type, payload_json, created_at, execution_mode, event_id, "
        "attempts, next_attempt_at, status FROM mtb_feedback_outbox "
        f"WHERE status = 'pending' AND event_type IN ({placeholders}) "
        "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
    )
    params: list[Any] = [*LIFECYCLE_FEEDBACK_EVENTS, now]
    if live_only:
        sql += "AND execution_mode = 'live' "
    sql += "ORDER BY id ASC LIMIT ?"
    params.append(int(limit))
    cur = conn.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


def get_feedback_by_event_id(
    conn: sqlite3.Connection, event_id: str
) -> dict[str, Any] | None:
    init_schema(conn)
    row = conn.execute(
        "SELECT * FROM mtb_feedback_outbox WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    return dict(row) if row else None


def mark_feedback_sent(conn: sqlite3.Connection, row_id: int) -> None:
    conn.execute(
        "UPDATE mtb_feedback_outbox SET status = 'sent', sent_at = ?, last_error = NULL "
        "WHERE id = ?",
        (_utc_now_iso(), row_id),
    )
    conn.commit()


def mark_feedback_terminal(
    conn: sqlite3.Connection, row_id: int, *, error: str | None = None
) -> None:
    conn.execute(
        "UPDATE mtb_feedback_outbox SET status = 'terminal', last_error = ? WHERE id = ?",
        (error, row_id),
    )
    conn.commit()


def schedule_feedback_retry(
    conn: sqlite3.Connection,
    row_id: int,
    *,
    attempts: int,
    next_attempt_at: str,
    error: str | None = None,
) -> None:
    conn.execute(
        "UPDATE mtb_feedback_outbox SET attempts = ?, next_attempt_at = ?, last_error = ? "
        "WHERE id = ? AND status = 'pending'",
        (int(attempts), next_attempt_at, error, row_id),
    )
    conn.commit()


def list_orders_for_signal(
    conn: sqlite3.Connection, signal_id: str
) -> list[dict[str, Any]]:
    cur = conn.execute(
        "SELECT * FROM orders WHERE signal_id = ? ORDER BY created_at ASC",
        (signal_id,),
    )
    return [dict(r) for r in cur.fetchall()]


_SNAPSHOT_SECRET_HINTS = (
    "api_key",
    "api_secret",
    "secret",
    "passphrase",
    "password",
    "token",
    "private_key",
)


def _sanitize_snapshot_contributors(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = str(raw)
    lowered = text.lower()
    for hint in _SNAPSHOT_SECRET_HINTS:
        if hint in lowered:
            return "{}"
    return text


DECISION_SNAPSHOT_RETENTION = 5000


def insert_decision_snapshot(conn: sqlite3.Connection, **fields: Any) -> int:
    """Persist an immutable, sanitized risk-decision snapshot. Insert-only."""
    now = _utc_now_iso()
    contributors = _sanitize_snapshot_contributors(fields.get("contributors_json"))
    conn.execute(
        """
        INSERT INTO decision_snapshots (
            correlation_id, signal_id, symbol, side, mode, outcome, reason,
            rejection_stage, policy_version, cap_source, equity_usdt, cap_pct,
            budget_usdt, open_risk_usdt, pending_risk_usdt, remaining_usdt,
            requested_risk_usdt, shortfall_usdt, qty_before_rounding,
            qty_after_rounding, state_freshness, contributors_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            fields.get("correlation_id"),
            fields.get("signal_id"),
            fields.get("symbol"),
            fields.get("side"),
            fields.get("mode"),
            fields.get("outcome"),
            fields.get("reason"),
            fields.get("rejection_stage"),
            fields.get("policy_version"),
            fields.get("cap_source"),
            fields.get("equity_usdt"),
            fields.get("cap_pct"),
            fields.get("budget_usdt"),
            fields.get("open_risk_usdt"),
            fields.get("pending_risk_usdt"),
            fields.get("remaining_usdt"),
            fields.get("requested_risk_usdt"),
            fields.get("shortfall_usdt"),
            fields.get("qty_before_rounding"),
            fields.get("qty_after_rounding"),
            fields.get("state_freshness"),
            contributors,
            fields.get("created_at") or now,
        ),
    )
    conn.commit()
    prune_decision_snapshots(conn)
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def prune_decision_snapshots(
    conn: sqlite3.Connection, *, keep: int = DECISION_SNAPSHOT_RETENTION
) -> int:
    keep_n = max(1, int(keep))
    cur = conn.execute("SELECT COUNT(*) FROM decision_snapshots")
    n = int(cur.fetchone()[0])
    if n <= keep_n:
        return 0
    drop = n - keep_n
    conn.execute(
        """
        DELETE FROM decision_snapshots WHERE id IN (
            SELECT id FROM decision_snapshots ORDER BY id ASC LIMIT ?
        )
        """,
        (drop,),
    )
    conn.commit()
    return drop


def list_decision_snapshots(
    conn: sqlite3.Connection, *, signal_id: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    if signal_id:
        cur = conn.execute(
            "SELECT * FROM decision_snapshots WHERE signal_id = ? ORDER BY id DESC LIMIT ?",
            (signal_id, int(limit)),
        )
    else:
        cur = conn.execute(
            "SELECT * FROM decision_snapshots ORDER BY id DESC LIMIT ?",
            (int(limit),),
        )
    return [dict(r) for r in cur.fetchall()]
