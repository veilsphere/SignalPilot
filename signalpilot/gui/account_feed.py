"""Account home: enriched MyTraderBot signal feed for the Simple dashboard."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from signalpilot.storage import db as storage

OutcomeKind = Literal["entered", "skipped", "pending", "closed"]


def _payload_fields(payload_json: str | None) -> tuple[str | None, str | None, str | None]:
    if not payload_json:
        return None, None, None
    try:
        data = json.loads(payload_json)
    except json.JSONDecodeError:
        return None, None, None
    symbol = data.get("symbol")
    side = data.get("side")
    status = data.get("status")
    return (
        str(symbol) if symbol is not None else None,
        str(side) if side is not None else None,
        str(status) if status is not None else None,
    )


def _normalize_reason_code(raw: str | None) -> str | None:
    if not raw:
        return None
    code = raw.split(":", 1)[0].strip()
    if not code:
        return None
    return re.sub(r"[^a-z0-9_]", "_", code.lower())


def classify_outcome(row: dict[str, Any]) -> tuple[OutcomeKind, str | None]:
    """Return outcome bucket and machine reason code for i18n lookup."""
    skip = row.get("skip_reason")
    if skip:
        return "skipped", _normalize_reason_code(str(skip))

    last_status = str(row.get("last_status") or "").lower()
    if last_status in ("closed", "cancelled", "expired"):
        pos_status = str(row.get("pos_status") or "").lower()
        if pos_status == "open":
            return "entered", None
        if row.get("order_status") in ("filled", "partially_filled", "open"):
            return "entered", None
        return "closed", None

    dlq = row.get("dlq_reason")
    if dlq:
        return "skipped", _normalize_reason_code(str(dlq))

    pos_status = str(row.get("pos_status") or "").lower()
    if pos_status == "open":
        return "entered", None

    order_status = row.get("order_status")
    if order_status in ("filled", "partially_filled", "open"):
        return "entered", None

    queue_status = row.get("queue_status")
    if queue_status in ("pending", "processing"):
        return "pending", None
    if queue_status == "done" and not skip:
        return "entered", None
    if queue_status == "expired":
        return "skipped", "queue_expired"

    return "pending", None


def build_signal_cards(conn, *, limit: int = 40) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for row in storage.fetch_signal_feed_rows(conn, limit=limit):
        payload_symbol, payload_side, payload_status = _payload_fields(row.get("payload_json"))
        symbol = row.get("pos_symbol") or row.get("order_symbol") or payload_symbol
        side = row.get("pos_side") or row.get("order_side") or payload_side
        status = row.get("last_status") or payload_status or "unknown"
        outcome, reason_code = classify_outcome(row)
        cards.append(
            {
                "signal_id": row["signal_id"],
                "symbol": symbol,
                "side": side,
                "status": status,
                "outcome": outcome,
                "reason_code": reason_code,
                "last_seen_at": row.get("last_seen_at"),
            }
        )
    return cards


def skip_reason_i18n_key(code: str | None) -> str:
    if not code:
        return "skip_reason_unknown"
    key = f"skip_reason_{code}"
    return key