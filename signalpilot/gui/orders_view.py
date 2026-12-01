"""Rich view model for /system/orders — display only; does not change trading behavior."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from signalpilot.gui.symbol_icons import icon_url as symbol_icon_url
from signalpilot.storage import db as storage

_HISTORY_LIMIT = 150

_OPEN_STATUSES = frozenset({"open", "partial", "new", "created"})
_WORKING_STATUSES = _OPEN_STATUSES | frozenset(
    {
        "submitting",
        "acknowledged",
        "partially_filled",
        "cancel_pending",
    }
)
_TERMINAL_FOR_HISTORY = frozenset({"closed", "rejected", "cancelled", "filled", "unknown"})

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
    if st in {s.lower() for s in ("SUBMITTING", "ACKNOWLEDGED", "PARTIALLY_FILLED", "CANCEL_PENDING")}:
        return True
    return st == "unknown"


def is_leftover_row(row: dict[str, Any], position: dict[str, Any] | None) -> bool:
    if not is_working_status(row.get("status")):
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
        return str(raw).strip()
    val = row.get(float_key)
    if val is None:
        return None
    return str(val)


def reason_keys(
    row: dict[str, Any],
    *,
    detail: str | None,
    is_leftover: bool,
) -> tuple[str, dict[str, str]]:
    """Return i18n key and replacement tokens for the main explanation line."""
    signal_id = str(row.get("signal_id") or "")
    st = _norm_status(row.get("status"))
    filled = float(row.get("filled") or 0)
    qty = row.get("qty")
    qty_f = float(qty) if qty is not None else None

    if is_leftover:
        return "order_explain_leftover", {}

    detail_l = (detail or "").lower()
    if detail and not _detail_is_noise(detail, signal_id or None):
        if any(h in detail_l for h in ("200004", "300003", "insufficient balance", "balance insufficient")):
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
                "filled": str(row.get("filled") if row.get("filled") is not None else filled),
                "qty": _display_decimal(row, "qty_decimal", "qty") or str(qty_f),
            }
        if qty_f is not None and filled >= qty_f:
            return "order_explain_filled", {}
        return "order_explain_closed_zero_fill", {}

    if st in ("partial", "partially_filled") and qty_f is not None and filled > 0:
        return "order_explain_partial_fill", {
            "filled": str(row.get("filled") if row.get("filled") is not None else filled),
            "qty": _display_decimal(row, "qty_decimal", "qty") or str(qty_f),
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


def _fetch_order_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}

    for row in storage.list_open_orders(conn):
        cid = str(row["client_order_id"])
        by_id[cid] = dict(row)

    for status in sorted(_TERMINAL_FOR_HISTORY):
        for row in storage.list_orders_with_status(conn, status):
            cid = str(row["client_order_id"])
            if cid not in by_id:
                by_id[cid] = dict(row)

    cur = conn.execute(
        """
        SELECT * FROM orders
        WHERE lower(status) NOT IN ('open', 'partial', 'new', 'created')
        ORDER BY updated_at DESC, created_at DESC
        LIMIT ?
        """,
        (_HISTORY_LIMIT,),
    )
    for raw in cur.fetchall():
        row = dict(raw)
        cid = str(row["client_order_id"])
        if cid not in by_id:
            by_id[cid] = row

    rows = list(by_id.values())
    rows.sort(key=lambda r: str(r.get("updated_at") or r.get("created_at") or ""), reverse=True)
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


def enrich_order_row(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    *,
    position: dict[str, Any] | None,
) -> dict[str, Any]:
    out = dict(row)
    cid = str(row.get("client_order_id") or "")
    detail = storage.latest_order_transition_detail(conn, cid) if cid else None
    if _detail_is_noise(detail, str(row.get("signal_id") or "") or None):
        detail = None

    is_leftover = is_leftover_row(row, position)
    bucket = order_bucket(row, is_leftover=is_leftover)
    explain_key, explain_vars = reason_keys(row, detail=detail, is_leftover=is_leftover)

    symbol = str(row.get("symbol") or "")
    out.update(
        {
            "bucket": bucket,
            "is_leftover": is_leftover,
            "icon_url": symbol_icon_url(symbol),
            "qty_display": _display_decimal(row, "qty_decimal", "qty"),
            "filled_display": (
                str(row.get("filled")) if row.get("filled") is not None else None
            ),
            "price_display": _display_decimal(row, "price_decimal", "price"),
            "stored_detail": detail if detail and not _detail_is_noise(detail, str(row.get("signal_id") or "")) else None,
            "raw_detail_for_muted": detail,
            "has_exchange_id": bool(str(row.get("exchange_order_id") or "").strip()),
            "explain_key": explain_key,
            "explain_vars": explain_vars,
            "status_chip_key": status_chip_key(row, is_leftover=is_leftover),
            "leg_key": leg_i18n_key(row.get("leg")),
            "side_key": side_i18n_key(row.get("side")),
            "side_class": {"order_side_buy": "side-buy", "order_side_sell": "side-sell"}.get(side_i18n_key(row.get("side")) or "", ""),
            "position_status": _norm_status(position.get("status")) if position else None,
        }
    )
    return out


def build_orders_page(conn: sqlite3.Connection, order_filter: str = "all") -> dict[str, Any]:
    filt = order_filter if order_filter in _FILTER_KEYS else "all"
    raw_rows = _fetch_order_rows(conn)
    signal_ids = {str(r.get("signal_id") or "") for r in raw_rows if r.get("signal_id")}
    positions = _positions_map(conn, signal_ids)

    enriched: list[dict[str, Any]] = []
    counts = {k: 0 for k in _FILTER_KEYS if k != "all"}
    for row in raw_rows:
        sid = str(row.get("signal_id") or "")
        pos = positions.get(sid)
        card = enrich_order_row(conn, row, position=pos)
        bucket = card["bucket"]
        if bucket in counts:
            counts[bucket] += 1
        enriched.append(card)

    counts["all"] = len(enriched)
    if filt != "all":
        enriched = [r for r in enriched if r["bucket"] == filt]

    return {
        "rows": enriched,
        "order_filter": filt,
        "order_counts": counts,
        "order_filters": list(_FILTER_KEYS),
    }