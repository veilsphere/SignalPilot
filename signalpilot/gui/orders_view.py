"""Rich view model for /system/orders — display only; does not change trading behavior."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from signalpilot.gui.symbol_icons import icon_url as symbol_icon_url
from signalpilot.gui.ui_format import fmt_num
from signalpilot.storage import db as storage

ORDERS_PAGE_SIZE = 25

_OPEN_STATUSES = frozenset({"open", "partial", "new", "created"})
_WORKING_STATUSES = _OPEN_STATUSES | frozenset(
    {
        "submitting",
        "acknowledged",
        "partially_filled",
        "cancel_pending",
    }
)
_FILTER_KEYS = ("all", "working", "leftover", "rejected", "unknown", "closed")

_REQUIRED_RE = re.compile(
    r"([\d][\d,.\s]*)\s+is required",
    re.IGNORECASE,
)
_BARE_ID_RE = re.compile(r"^[0-9a-f]{6,32}$", re.IGNORECASE)


def _norm_status(status: Any) -> str:
    return str(status or "").strip().lower()


def is_working_status(status: Any) -> bool:
    st = _norm_status(status)
    if st in _WORKING_STATUSES:
        return True
    if st in {
        s.lower() for s in ("SUBMITTING", "ACKNOWLEDGED", "PARTIALLY_FILLED", "CANCEL_PENDING")
    }:
        return True
    return st == "unknown"


def _is_entry_leg(leg: Any) -> bool:
    text = str(leg or "").strip().lower()
    return text == "entry" or text.startswith("entry")


def is_leftover_row(row: dict[str, Any], position: dict[str, Any] | None) -> bool:
    if not is_working_status(row.get("status")):
        return False
    if _is_entry_leg(row.get("leg")):
        return False
    if position is None:
        return True
    pst = _norm_status(position.get("status"))
    if pst != "open":
        return True
    try:
        qty = float(position.get("qty") or 0)
    except (TypeError, ValueError):
        qty = 0.0
    return qty <= 0


def order_bucket(row: dict[str, Any], *, is_leftover: bool) -> str:
    if is_leftover:
        return "leftover"
    st = _norm_status(row.get("status"))
    if st == "rejected":
        return "rejected"
    if st == "unknown":
        return "unknown"
    if st in ("closed", "filled", "cancelled") or st in ("filled", "cancelled"):
        return "closed"
    if is_working_status(st) and st != "unknown":
        return "working"
    return "closed"


def _detail_is_noise(detail: str | None, signal_id: str | None) -> bool:
    if not detail:
        return True
    text = detail.strip()
    if not text:
        return True
    if signal_id and text == signal_id:
        return True
    if _BARE_ID_RE.fullmatch(text):
        return True
    return False


def _extract_required_amount(detail: str) -> str | None:
    m = _REQUIRED_RE.search(detail)
    if not m:
        return None
    return m.group(1).strip()


def _display_decimal(row: dict[str, Any], dec_key: str, float_key: str) -> str | None:
    raw = row.get(dec_key)
    if raw is not None and str(raw).strip():
        return fmt_num(str(raw).strip())
    val = row.get(float_key)
    if val is None:
        return None
    return fmt_num(val)


def reason_keys(
    row: dict[str, Any],
    *,
    detail: str | None,
    is_leftover: bool,
    exchange_event: dict[str, Any] | None = None,
) -> tuple[str, dict[str, str]]:
    """Return i18n key and replacement tokens for the main explanation line."""
    signal_id = str(row.get("signal_id") or "")
    st = _norm_status(row.get("status"))
    filled = float(row.get("filled") or 0)
    qty = row.get("qty")
    qty_f = float(qty) if qty is not None else None

    if is_leftover:
        return "order_explain_leftover", {}

    if exchange_event:
        code = str(exchange_event.get("venue_code") or "").strip()
        msg = str(exchange_event.get("venue_message") or "").strip()
        if code in ("429", "429000", "1015") or str(exchange_event.get("http_status")) == "429":
            return "order_explain_rate_limited", {}
        if code and code != "200000":
            return "order_explain_kucoin_code", {
                "code": code,
                "message": msg or detail or "—",
            }

    detail_l = (detail or "").lower()
    if detail and not _detail_is_noise(detail, signal_id or None):
        if any(
            h in detail_l
            for h in ("200004", "300003", "insufficient balance", "balance insufficient")
        ):
            amount = _extract_required_amount(detail)
            if amount:
                return "order_explain_insufficient_balance_amount", {"amount": amount}
            return "order_explain_insufficient_balance", {}
        if any(h in detail_l for h in ("400100", "increment invalid", "order size increment")):
            return "order_explain_increment", {}
        if any(h in detail_l for h in ("exchange_lookup_empty", "not found on the exchange")):
            return "order_explain_not_on_exchange", {}
        if "price_not_near_entry_after_max_age" in detail_l:
            return "skip_reason_price_not_near_entry_after_max_age", {}
        if "price_not_near_entry" in detail_l:
            return "skip_reason_price_not_near_entry", {}

    if st == "rejected":
        if detail and not _detail_is_noise(detail, signal_id or None):
            return "order_explain_detail", {"detail": detail}
        return "order_explain_rejected", {}

    if st in ("cancelled", "cancel_pending"):
        return "order_explain_cancelled", {}

    if st == "unknown":
        if detail and not _detail_is_noise(detail, signal_id or None):
            return "order_explain_detail", {"detail": detail}
        return "order_explain_unknown_status", {}

    if st == "closed" or st == "filled":
        if filled <= 0:
            return "order_explain_closed_zero_fill", {}
        if qty_f is not None and 0 < filled < qty_f:
            return "order_explain_partial_fill", {
                "filled": fmt_num(row.get("filled") if row.get("filled") is not None else filled),
                "qty": _display_decimal(row, "qty_decimal", "qty") or fmt_num(qty_f),
            }
        if qty_f is not None and filled >= qty_f:
            return "order_explain_filled", {}
        return "order_explain_closed_zero_fill", {}

    if st in ("partial", "partially_filled") and qty_f is not None and filled > 0:
        return "order_explain_partial_fill", {
            "filled": fmt_num(row.get("filled") if row.get("filled") is not None else filled),
            "qty": _display_decimal(row, "qty_decimal", "qty") or fmt_num(qty_f),
        }

    if is_working_status(st):
        return "order_explain_working", {}

    if detail and not _detail_is_noise(detail, signal_id or None):
        return "order_explain_detail", {"detail": detail}
    return "order_explain_status_fallback", {"status": st or "—"}


def status_chip_key(row: dict[str, Any], *, is_leftover: bool) -> str:
    if is_leftover:
        return "order_status_chip_leftover"
    st = _norm_status(row.get("status"))
    mapping = {
        "open": "order_status_chip_open",
        "new": "order_status_chip_open",
        "created": "order_status_chip_open",
        "partial": "order_status_chip_partial",
        "partially_filled": "order_status_chip_partial",
        "closed": "order_status_chip_closed",
        "filled": "order_status_chip_filled",
        "rejected": "order_status_chip_rejected",
        "unknown": "order_status_chip_unknown",
        "cancelled": "order_status_chip_cancelled",
        "cancel_pending": "order_status_chip_cancelled",
        "submitting": "order_status_chip_submitting",
        "acknowledged": "order_status_chip_acknowledged",
    }
    return mapping.get(st, "order_status_chip_closed")


def leg_i18n_key(leg: Any) -> str:
    leg_s = str(leg or "").strip().lower()
    keys = {
        "entry": "order_leg_entry",
        "sl": "order_leg_sl",
        "tp1": "order_leg_tp1",
        "tp2": "order_leg_tp2",
        "tp3": "order_leg_tp3",
    }
    return keys.get(leg_s, "order_leg_other")


def side_i18n_key(side: Any) -> str | None:
    s = str(side or "").strip().lower()
    if s in ("buy", "long"):
        return "order_side_buy"
    if s in ("sell", "short"):
        return "order_side_sell"
    return None


_WORKING_STATUSES_SQL = (
    "'open', 'partial', 'new', 'created', 'submitting', 'acknowledged', "
    "'partially_filled', 'cancel_pending', 'unknown'"
)


def _order_bucket_expr() -> str:
    working = _WORKING_STATUSES_SQL
    return f"""
    CASE
        WHEN LOWER(COALESCE(o.status, '')) IN ({working})
             AND LOWER(COALESCE(o.leg, '')) NOT IN ('entry')
             AND (LOWER(COALESCE(o.leg, '')) NOT LIKE 'entry%')
             AND (pos.signal_id IS NULL
                  OR LOWER(COALESCE(pos.status, '')) != 'open'
                  OR COALESCE(pos.qty, 0) <= 0) THEN 'leftover'
        WHEN LOWER(COALESCE(o.status, '')) = 'rejected' THEN 'rejected'
        WHEN LOWER(COALESCE(o.status, '')) = 'unknown' THEN 'unknown'
        WHEN LOWER(COALESCE(o.status, '')) IN ('closed', 'filled', 'cancelled') THEN 'closed'
        WHEN LOWER(COALESCE(o.status, '')) IN ({working})
             AND LOWER(COALESCE(o.status, '')) != 'unknown' THEN 'working'
        ELSE 'closed'
    END
    """


def _orders_subquery_sql() -> str:
    bucket = _order_bucket_expr()
    return f"""
        SELECT o.*, {bucket} AS _bucket
        FROM orders o
        LEFT JOIN positions pos ON pos.signal_id = o.signal_id
    """


def positions_by_signal(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    cur = conn.execute("SELECT * FROM positions")
    return {str(row["signal_id"]): dict(row) for row in cur.fetchall()}


def live_open_orders(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Open/partial rows that are still live (excludes leftover protective orders)."""
    pos_map = positions_by_signal(conn)
    return [
        row
        for row in storage.list_open_orders(conn)
        if not is_leftover_row(row, pos_map.get(str(row.get("signal_id") or "")))
    ]


def _count_order_buckets(conn: sqlite3.Connection) -> dict[str, int]:
    sql = f"""
        SELECT _bucket AS bucket, COUNT(*) AS n FROM ({_orders_subquery_sql()})
        GROUP BY _bucket
    """
    cur = conn.execute(sql)
    counts = {k: 0 for k in _FILTER_KEYS if k != "all"}
    for row in cur.fetchall():
        b = str(row["bucket"])
        if b in counts:
            counts[b] = int(row["n"])
    counts["all"] = sum(counts.values())
    return counts


def _fetch_orders_page(
    conn: sqlite3.Connection,
    *,
    bucket_filter: str,
    limit: int,
    offset: int,
) -> list[dict[str, Any]]:
    sub = _orders_subquery_sql()
    if bucket_filter == "all":
        sql = f"""
            SELECT * FROM ({sub}) s
            ORDER BY (SELECT MAX(x.updated_at) FROM orders x WHERE x.signal_id = s.signal_id) DESC,
                     s.signal_id, CASE LOWER(COALESCE(s.leg, ''))
                     WHEN 'entry' THEN 0 WHEN 'sl' THEN 1
                 WHEN 'tp1' THEN 2
                 WHEN 'tp2' THEN 3 WHEN 'tp3' THEN 4 ELSE 9 END, s.created_at
            LIMIT ? OFFSET ?
        """
        params: tuple[Any, ...] = (limit, offset)
    else:
        sql = f"""
            SELECT * FROM ({sub}) s
            WHERE s._bucket = ?
            ORDER BY (SELECT MAX(x.updated_at) FROM orders x WHERE x.signal_id = s.signal_id) DESC,
                     s.signal_id, CASE LOWER(COALESCE(s.leg, ''))
                     WHEN 'entry' THEN 0 WHEN 'sl' THEN 1
                 WHEN 'tp1' THEN 2
                 WHEN 'tp2' THEN 3 WHEN 'tp3' THEN 4 ELSE 9 END, s.created_at
            LIMIT ? OFFSET ?
        """
        params = (bucket_filter, limit, offset)
    cur = conn.execute(sql, params)
    rows: list[dict[str, Any]] = []
    for raw in cur.fetchall():
        row = dict(raw)
        row.pop("_bucket", None)
        rows.append(row)
    return rows


def _positions_map(conn: sqlite3.Connection, signal_ids: set[str]) -> dict[str, dict[str, Any]]:
    if not signal_ids:
        return {}
    placeholders = ",".join("?" * len(signal_ids))
    cur = conn.execute(
        f"SELECT * FROM positions WHERE signal_id IN ({placeholders})",
        tuple(sorted(signal_ids)),
    )
    return {str(r["signal_id"]): dict(r) for r in cur.fetchall()}


_UNSET = object()


def enrich_order_row(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    *,
    position: dict[str, Any] | None,
    transition_detail: Any = _UNSET,
) -> dict[str, Any]:
    out = dict(row)
    cid = str(row.get("client_order_id") or "")
    if transition_detail is _UNSET:
        detail = storage.latest_order_transition_detail(conn, cid) if cid else None
    else:
        detail = transition_detail
    if _detail_is_noise(detail, str(row.get("signal_id") or "") or None):
        detail = None

    exchange_event = None
    if cid:
        from signalpilot.execution.order_audit import latest_order_event_for_client

        exchange_event = latest_order_event_for_client(conn, cid)

    is_leftover = is_leftover_row(row, position)
    bucket = order_bucket(row, is_leftover=is_leftover)
    explain_key, explain_vars = reason_keys(
        row, detail=detail, is_leftover=is_leftover, exchange_event=exchange_event
    )

    symbol = str(row.get("symbol") or "")
    out.update(
        {
            "bucket": bucket,
            "is_leftover": is_leftover,
            "icon_url": symbol_icon_url(symbol),
            "qty_display": _display_decimal(row, "qty_decimal", "qty"),
            "filled_display": (
                fmt_num(row.get("filled")) if row.get("filled") is not None else None
            ),
            "price_display": _display_decimal(row, "price_decimal", "price"),
            "stored_detail": detail
            if detail and not _detail_is_noise(detail, str(row.get("signal_id") or ""))
            else None,
            "raw_detail_for_muted": detail,
            "has_exchange_id": bool(str(row.get("exchange_order_id") or "").strip()),
            "explain_key": explain_key,
            "explain_vars": explain_vars,
            "status_chip_key": status_chip_key(row, is_leftover=is_leftover),
            "leg_key": leg_i18n_key(row.get("leg")),
            "side_key": side_i18n_key(row.get("side")),
            "side_class": {"order_side_buy": "side-buy", "order_side_sell": "side-sell"}.get(
                side_i18n_key(row.get("side")) or "", ""
            ),
            "position_status": _norm_status(position.get("status")) if position else None,
        }
    )
    return out


def build_orders_page(
    conn: sqlite3.Connection,
    order_filter: str = "all",
    *,
    page: int = 1,
    page_size: int = ORDERS_PAGE_SIZE,
) -> dict[str, Any]:
    from signalpilot.gui.pagination import build_pager_context, page_bounds

    filt = order_filter if order_filter in _FILTER_KEYS else "all"
    counts = _count_order_buckets(conn)
    total_filtered = counts["all"] if filt == "all" else counts.get(filt, 0)
    page, _pages, offset = page_bounds(page=page, page_size=page_size, total=total_filtered)
    raw_rows = _fetch_orders_page(conn, bucket_filter=filt, limit=page_size, offset=offset)
    signal_ids = {str(r.get("signal_id") or "") for r in raw_rows if r.get("signal_id")}
    positions = _positions_map(conn, signal_ids)
    client_ids = [str(r.get("client_order_id") or "") for r in raw_rows if r.get("client_order_id")]
    details = storage.latest_order_transition_details_batch(conn, client_ids)

    enriched: list[dict[str, Any]] = []
    for row in raw_rows:
        sid = str(row.get("signal_id") or "")
        pos = positions.get(sid)
        cid = str(row.get("client_order_id") or "")
        card = enrich_order_row(
            conn,
            row,
            position=pos,
            transition_detail=details.get(cid),
        )
        enriched.append(card)

    pager = build_pager_context(
        base_path="/system/orders",
        page=page,
        page_size=page_size,
        total=total_filtered,
        query={"filter": filt} if filt != "all" else {},
    )
    return {
        "rows": enriched,
        "order_filter": filt,
        "order_counts": counts,
        "order_filters": list(_FILTER_KEYS),
        **pager,
    }
