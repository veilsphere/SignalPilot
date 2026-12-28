"""Durable exchange order events + operator audit mirror."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any, Literal

from signalpilot.logging_setup import redact_text
from signalpilot.operator_audit import append_operator_audit
from signalpilot.storage import db as storage

Intent = Literal["place", "close", "cancel", "amend", "reject", "skip", "request"]
Outcome = Literal["success", "failure", "rejected", "skipped"]

_TEXT_CAP = 500
_FIELD_CAP = 240

_AUDIT_BY_INTENT_OUTCOME: dict[tuple[str, str], tuple[str, str]] = {
    ("place", "success"): ("order_place", "trading"),
    ("place", "failure"): ("order_place_failed", "errors"),
    ("place", "rejected"): ("order_rejected", "errors"),
    ("place", "skipped"): ("order_skipped", "trading"),
    ("close", "success"): ("order_close", "trading"),
    ("close", "failure"): ("order_close_failed", "errors"),
    ("cancel", "success"): ("order_cancel", "trading"),
    ("cancel", "failure"): ("order_cancel_failed", "errors"),
    ("reject", "rejected"): ("order_rejected", "errors"),
    ("skip", "skipped"): ("order_skipped", "trading"),
    ("request", "failure"): ("exchange_error", "errors"),
}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _field(value: Any) -> str | None:
    if value is None:
        return None
    text = redact_text(str(value)).strip()
    if not text:
        return None
    if len(text) > _FIELD_CAP:
        return text[:_FIELD_CAP] + "…"
    return text


def _audit_action(intent: Intent, outcome: Outcome) -> tuple[str, str] | None:
    key = (intent, outcome)
    if key in _AUDIT_BY_INTENT_OUTCOME:
        return _AUDIT_BY_INTENT_OUTCOME[key]
    if outcome in ("failure", "rejected"):
        return "exchange_error", "errors"
    return None


def _human_detail(
    *,
    venue: str,
    market_type: str | None,
    symbol: str | None,
    side: str | None,
    leg: str | None,
    intent: Intent,
    outcome: Outcome,
    client_order_id: str | None,
    exchange_order_id: str | None,
    qty: str | None,
    price: str | None,
    venue_code: str | None,
    venue_message: str | None,
    request_id: str | None,
    http_status: int | None,
    detail: str | None,
) -> str:
    parts = [
        f"venue={venue}",
        f"market={market_type or '—'}",
        f"intent={intent}",
        f"outcome={outcome}",
    ]
    if symbol:
        parts.append(f"symbol={symbol}")
    if side:
        parts.append(f"side={side}")
    if leg:
        parts.append(f"leg={leg}")
    if client_order_id:
        parts.append(f"client={client_order_id}")
    if exchange_order_id:
        parts.append(f"exchange={exchange_order_id}")
    if qty:
        parts.append(f"qty={qty}")
    if price:
        parts.append(f"price={price}")
    if venue_code:
        parts.append(f"code={venue_code}")
    if venue_message:
        parts.append(f"msg={venue_message}")
    if request_id:
        parts.append(f"req={request_id}")
    if http_status is not None:
        parts.append(f"http={http_status}")
    if detail:
        parts.append(redact_text(detail))
    text = " | ".join(parts)
    if len(text) > 2000:
        return text[:2000] + "…"
    return text


def record_order_event(
    conn: sqlite3.Connection,
    *,
    venue: str,
    market_type: str | None = None,
    symbol: str | None = None,
    side: str | None = None,
    leg: str | None = None,
    intent: Intent,
    outcome: Outcome,
    client_order_id: str | None = None,
    exchange_order_id: str | None = None,
    qty: str | float | None = None,
    price: str | float | None = None,
    signal_id: str | None = None,
    venue_code: str | None = None,
    venue_message: str | None = None,
    request_id: str | None = None,
    http_status: int | None = None,
    detail: str | None = None,
    operator_visible: bool = True,
) -> int | None:
    """Persist one row in ``exchange_order_events`` and mirror to operator audit."""
    storage.init_schema(conn)
    qty_t = _field(qty)
    price_t = _field(price)
    detail_t = _field(detail)
    cur = conn.execute(
        """
        INSERT INTO exchange_order_events (
            created_at, venue, market_type, symbol, side, leg, intent, outcome,
            client_order_id, exchange_order_id, qty, price, signal_id,
            venue_code, venue_message, request_id, http_status, detail
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _utc_now(),
            _field(venue),
            _field(market_type),
            _field(symbol),
            _field(side),
            _field(leg),
            intent,
            outcome,
            _field(client_order_id),
            _field(exchange_order_id),
            qty_t,
            price_t,
            _field(signal_id),
            _field(venue_code),
            _field(venue_message),
            _field(request_id),
            str(http_status) if http_status is not None else None,
            detail_t,
        ),
    )
    conn.commit()
    row_id = int(cur.lastrowid) if cur.lastrowid is not None else None

    if operator_visible:
        mapped = _audit_action(intent, outcome)
        if mapped is not None:
            action, category = mapped
            append_operator_audit(
                conn,
                action=action,
                category=category,
                actor="worker",
                source="execution",
                detail=_human_detail(
                    venue=venue,
                    market_type=market_type,
                    symbol=symbol,
                    side=side,
                    leg=leg,
                    intent=intent,
                    outcome=outcome,
                    client_order_id=client_order_id,
                    exchange_order_id=exchange_order_id,
                    qty=qty_t,
                    price=price_t,
                    venue_code=venue_code,
                    venue_message=venue_message,
                    request_id=request_id,
                    http_status=http_status,
                    detail=detail,
                ),
            )
    return row_id


def record_adapter_exchange_event(
    conn: sqlite3.Connection,
    *,
    venue: str,
    market_type: str | None,
    method: str,
    path: str,
    venue_code: str | None = None,
    venue_message: str | None = None,
    request_id: str | None = None,
    http_status: int | None = None,
    detail: str | None = None,
    is_rate_limited: bool = False,
    operator_visible: bool = True,
) -> None:
    """Hook callback from KuCoin adapter for raw REST failures."""
    if not operator_visible:
        record_order_event(
            conn,
            venue=venue,
            market_type=market_type,
            intent="request",
            outcome="failure",
            venue_code=venue_code,
            venue_message=venue_message,
            request_id=request_id,
            http_status=http_status,
            detail=detail or f"{method} {path}",
            operator_visible=False,
        )
        return
    # Auth / rate limit / 5xx / definite business errors → operator visible
    show = bool(
        is_rate_limited
        or http_status in (401, 403, 429)
        or (http_status is not None and http_status >= 500)
        or (venue_code is not None and venue_code not in ("200000", None))
    )
    record_order_event(
        conn,
        venue=venue,
        market_type=market_type,
        intent="request",
        outcome="failure",
        venue_code=venue_code,
        venue_message=venue_message,
        request_id=request_id,
        http_status=http_status,
        detail=detail or f"{method} {path}",
        operator_visible=show,
    )


def list_order_events_for_client(
    conn: sqlite3.Connection, client_order_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    storage.init_schema(conn)
    cur = conn.execute(
        """
        SELECT * FROM exchange_order_events
        WHERE client_order_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (client_order_id, limit),
    )
    return [dict(r) for r in cur.fetchall()]


def latest_order_event_for_client(
    conn: sqlite3.Connection, client_order_id: str
) -> dict[str, Any] | None:
    rows = list_order_events_for_client(conn, client_order_id, limit=1)
    return rows[0] if rows else None
