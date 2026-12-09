"""Read-only, display-only queries for the Positions history / Queue / Transitions views.

Nothing here writes to the database or talks to an exchange.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from signalpilot.analytics.exchange_pnl import history_pnl_summary, pnl_by_signal
from signalpilot.gui.pagination import build_pager_context, page_bounds
from signalpilot.gui.symbol_icons import icon_url

HISTORY_PAGE_SIZE = 20
TRANSITIONS_PAGE_SIZE = 50

_OPEN_STATUSES = ("open", "unprotected", "protected", "partially_closed")


def closed_positions_page(
    conn: sqlite3.Connection, *, page: int = 1, page_size: int = HISTORY_PAGE_SIZE
) -> dict[str, Any]:
    """Closed (flat) positions, newest first, one row per signal.

    The entry order is looked up with a grouped sub-select so the join can never
    multiply rows (one position row per signal_id; at most one entry fill per signal).
    """
    marks = ",".join("?" for _ in _OPEN_STATUSES)
    where = f"LOWER(COALESCE(p.status,'')) NOT IN ({marks})"
    total = int(
        conn.execute(
            f"SELECT COUNT(*) FROM positions p WHERE {where}", _OPEN_STATUSES
        ).fetchone()[0]
    )
    page, _pages, offset = page_bounds(page=page, page_size=page_size, total=total)
    cur = conn.execute(
        f"""
        SELECT p.signal_id, p.symbol, p.side, p.entry_price, p.updated_at,
               e.filled AS entry_filled, e.qty AS entry_qty, e.created_at AS opened_at
        FROM positions p
        LEFT JOIN (
            SELECT signal_id, MAX(filled) AS filled, MAX(qty) AS qty, MIN(created_at) AS created_at
            FROM orders WHERE LOWER(COALESCE(leg,'')) = 'entry' GROUP BY signal_id
        ) e ON e.signal_id = p.signal_id
        WHERE {where}
        ORDER BY p.updated_at DESC, p.signal_id
        LIMIT ? OFFSET ?
        """,
        (*_OPEN_STATUSES, page_size, offset),
    )
    rows: list[dict[str, Any]] = []
    for raw in cur.fetchall():
        r = dict(raw)
        filled = float(r.get("entry_filled") or 0)
        r["never_filled"] = filled <= 0
        r["icon_url"] = icon_url(str(r.get("symbol") or ""))
        rows.append(r)
    summary = history_pnl_summary(conn, rows)
    pnl_map = summary.get("by_signal") or pnl_by_signal(
        conn, [str(r["signal_id"]) for r in rows]
    )
    for r in rows:
        r["exchange_pnl"] = pnl_map.get(str(r["signal_id"]))
    pager = build_pager_context(
        base_path="/system/positions",
        page=page,
        page_size=page_size,
        total=total,
        query={"tab": "history"},
    )
    return {
        "history_rows": rows,
        "history_total": total,
        "history_pnl_summary": summary,
        **pager,
    }


def queue_signal_counts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Queue rows per status AND how many distinct signals they belong to.

    The MyTraderBot site bumps ``updated_at`` on every poll, which changes the content
    hash, so one signal can leave hundreds of queue rows. Showing both numbers makes
    that obvious.
    """
    cur = conn.execute(
        "SELECT status, COUNT(*) AS n, COUNT(DISTINCT signal_id) AS signals "
        "FROM signal_queue GROUP BY status ORDER BY status"
    )
    return [dict(r) for r in cur.fetchall()]


def transition_entity_types(conn: sqlite3.Connection) -> list[str]:
    cur = conn.execute("SELECT DISTINCT entity_type FROM state_transitions ORDER BY 1")
    return [str(r[0]) for r in cur.fetchall() if r[0]]


def transitions_page(
    conn: sqlite3.Connection,
    *,
    entity: str = "all",
    page: int = 1,
    page_size: int = TRANSITIONS_PAGE_SIZE,
) -> dict[str, Any]:
    """State transitions newest first, optional entity-type filter, repeats collapsed."""
    types = transition_entity_types(conn)
    ent = entity if entity in types else "all"
    where, params = ("", ()) if ent == "all" else ("WHERE entity_type = ?", (ent,))
    total = int(
        conn.execute(f"SELECT COUNT(*) FROM state_transitions {where}", params).fetchone()[0]
    )
    page, _pages, offset = page_bounds(page=page, page_size=page_size, total=total)
    cur = conn.execute(
        f"""
        SELECT entity_type, entity_id, from_state, to_state, detail, created_at
        FROM state_transitions {where}
        ORDER BY id DESC LIMIT ? OFFSET ?
        """,
        (*params, page_size, offset),
    )
    collapsed: list[dict[str, Any]] = []
    for raw in cur.fetchall():
        r = dict(raw)
        key = (r["entity_type"], r["entity_id"], r["from_state"], r["to_state"], r["detail"])
        if collapsed and collapsed[-1]["_key"] == key:
            collapsed[-1]["repeat"] += 1
            collapsed[-1]["first_at"] = r["created_at"]
            continue
        r["_key"] = key
        r["repeat"] = 1
        r["first_at"] = r["created_at"]
        collapsed.append(r)
    pager = build_pager_context(
        base_path="/system/transitions",
        page=page,
        page_size=page_size,
        total=total,
        query={"entity": ent} if ent != "all" else {},
    )
    return {
        "rows": collapsed,
        "entity_filter": ent,
        "entity_types": types,
        **pager,
    }
