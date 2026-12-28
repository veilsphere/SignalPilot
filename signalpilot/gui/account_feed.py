"""Account home: enriched MyTraderBot signal feed for the Simple dashboard."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from signalpilot.gui.symbol_icons import icon_slug, icon_url
from signalpilot.storage import db as storage

_FEED_TZ = ZoneInfo("Europe/Berlin")

OutcomeKind = Literal["entered", "skipped", "pending", "closed"]


def _load_payload(payload_json: str | None) -> dict[str, Any]:
    if not payload_json:
        return {}
    try:
        data = json.loads(payload_json)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _payload_fields(payload_json: str | None) -> tuple[str | None, str | None, str | None]:
    data = _load_payload(payload_json)
    symbol = data.get("symbol")
    side = data.get("side")
    status = data.get("status")
    return (
        str(symbol) if symbol is not None else None,
        str(side) if side is not None else None,
        str(status) if status is not None else None,
    )


def _nonempty(value: Any) -> Any | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _as_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def format_compact_number(value: Any) -> str | None:
    """Format a stored number without inventing precision or units."""
    number = _as_number(value)
    if number is None:
        if value is None or value == "":
            return None
        return str(value)
    if number.is_integer() and abs(number) < 1e12:
        return str(int(number))
    text = f"{number:.10f}".rstrip("0").rstrip(".")
    return text or "0"


def _tp_prices(raw: Any) -> list[float]:
    if not isinstance(raw, list):
        return []
    prices: list[float] = []
    for item in raw:
        if isinstance(item, dict):
            price = _as_number(item.get("price"))
        else:
            price = _as_number(item)
        if price is not None:
            prices.append(price)
    return prices


def _payload_info(payload_json: str | None) -> dict[str, Any]:
    data = _load_payload(payload_json)
    if not data:
        return {}
    info: dict[str, Any] = {}
    for key in (
        "symbol",
        "side",
        "status",
        "exchange",
        "market_type",
        "timeframe",
        "strategy_name",
        "strategy_id",
        "channel",
        "close_reason",
        "created_at",
    ):
        value = _nonempty(data.get(key))
        if value is not None:
            info[key] = value
    for key in (
        "entry",
        "sl",
        "initial_sl",
        "leverage",
        "score",
        "close_price",
        "account_risk_pct",
        "account_risk_frac",
        "position_notional_pct",
        "rank",
    ):
        number = _as_number(data.get(key))
        if number is not None:
            info[key] = number
    tps = _tp_prices(data.get("tps"))
    if tps:
        info["tps"] = tps
    zone = data.get("entry_zone")
    if isinstance(zone, dict):
        low = _as_number(zone.get("low"))
        high = _as_number(zone.get("high"))
        if low is not None or high is not None:
            info["entry_zone"] = {"low": low, "high": high}
    return info


def _resolved_tp_display(payload: dict[str, Any] | None) -> str | None:
    """Show actionable TP plan (legacy_single_tp → TP1 @ 100%), not raw buggy portions."""
    if not payload:
        return None
    try:
        from signalpilot.execution.tp_plan import resolve_tp_plan
        from signalpilot.signals.models import normalize_signal

        sig = normalize_signal(payload if "id" in payload else {**payload, "id": "_"})
        if sig is None or not sig.tps:
            return None
        plan = resolve_tp_plan(sig, tp_split="even")
        if not plan.legs:
            return None
        parts: list[str] = []
        for leg in plan.legs:
            px = format_compact_number(leg.price) or str(leg.price)
            pct = f"{leg.portion * 100:.0f}%"
            parts.append(f"{px} ({pct})")
        return " · ".join(parts)
    except Exception:  # noqa: BLE001 - display best-effort
        return None


def _normalize_reason_code(raw: str | None) -> str | None:
    if not raw:
        return None
    code = raw.split(":", 1)[0].strip()
    if not code:
        return None
    return re.sub(r"[^a-z0-9_]", "_", code.lower())


def format_feed_timestamp(iso_str: str | None) -> str:
    """Human-friendly display time in Europe/Berlin; keeps parsing tolerant of ISO variants."""
    if not iso_str:
        return ""
    raw = iso_str.strip()
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        local = dt.astimezone(_FEED_TZ)
        today = datetime.now(_FEED_TZ).date()
        if local.date() == today:
            return local.strftime("%H:%M")
        return local.strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return raw.split("+")[0].split(".")[0].replace("T", " ")


def classify_outcome(row: dict[str, Any]) -> tuple[OutcomeKind, str | None]:
    """Return outcome bucket and machine reason code for i18n lookup."""
    from signalpilot.execution.entry_expiry import is_confirmed_unfilled_expired

    if is_confirmed_unfilled_expired(row):
        return "skipped", "entry_expired"

    pos_status = str(row.get("pos_status") or "").lower()
    if pos_status == "closed":
        return "closed", None

    skip = row.get("skip_reason")
    if skip:
        return "skipped", _normalize_reason_code(str(skip))

    if int(row.get("locally_closed") or 0):
        return "closed", None
    site_status = str(row.get("site_status") or row.get("last_status") or "").lower()
    last_status = str(row.get("last_status") or "").lower()
    if site_status in ("closed", "cancelled", "expired") or last_status in (
        "closed",
        "cancelled",
        "expired",
    ):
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


def _pick(*values: Any) -> Any:
    for value in values:
        if _nonempty(value) is not None:
            return value
    return None


def _qty_value(row: dict[str, Any]) -> Any:
    pos_qty = _as_number(row.get("pos_qty"))
    if pos_qty is not None:
        return pos_qty
    filled = _as_number(row.get("order_filled"))
    if filled is not None and filled > 0:
        return filled
    return _as_number(row.get("order_qty"))


def _same_coin_counts(conn) -> dict[str, int]:
    """How many distinct signals exist per coin (display hint, e.g. WIF has two)."""
    try:
        cur = conn.execute(
            "SELECT symbol, COUNT(*) AS n FROM processed_signals "
            "WHERE symbol IS NOT NULL AND symbol != '' GROUP BY symbol"
        )
        return {str(r[0]): int(r[1]) for r in cur.fetchall()}
    except Exception:  # noqa: BLE001 - older DBs without the column
        return {}


def build_signal_cards(conn, *, limit: int = 40, offset: int = 0) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    same_coin = _same_coin_counts(conn)
    for row in storage.fetch_signal_feed_rows(conn, limit=limit, offset=offset):
        payload = _payload_info(row.get("payload_json"))
        dlq = _payload_info(row.get("dlq_payload_json"))
        symbol = _pick(
            row.get("pos_symbol"),
            row.get("order_symbol"),
            row.get("symbol"),
            payload.get("symbol"),
            dlq.get("symbol"),
        )
        side = _pick(
            row.get("pos_side"),
            row.get("order_side"),
            row.get("side"),
            payload.get("side"),
            dlq.get("side"),
        )
        pos_status = str(row.get("pos_status") or "").lower()
        last_status = str(row.get("last_status") or "").lower()
        site_status = str(row.get("site_status") or "").lower()
        locally_closed = bool(int(row.get("locally_closed") or 0))
        if (
            pos_status == "closed"
            or locally_closed
            or last_status
            in (
                "closed",
                "cancelled",
                "expired",
            )
        ):
            # Prefer site terminal label when known; otherwise show local closed.
            if site_status in ("closed", "cancelled", "expired"):
                status = row.get("site_status") or "closed"
            else:
                status = (
                    "closed"
                    if pos_status == "closed" or locally_closed
                    else (row.get("last_status") or "closed")
                )
        else:
            status = (
                _pick(
                    row.get("site_status"),
                    row.get("last_status"),
                    payload.get("status"),
                    dlq.get("status"),
                )
                or "unknown"
            )
        outcome, reason_code = classify_outcome(row)
        entry = _pick(row.get("pos_entry_price"), payload.get("entry"), dlq.get("entry"))
        sl = _pick(
            payload.get("initial_sl"), payload.get("sl"), dlq.get("initial_sl"), dlq.get("sl")
        )
        tps = payload.get("tps") or dlq.get("tps")
        leverage = _pick(payload.get("leverage"), dlq.get("leverage"))
        qty = _qty_value(row)
        exchange = _pick(payload.get("exchange"), dlq.get("exchange"))
        market_type = _pick(payload.get("market_type"), dlq.get("market_type"))
        timeframe = _pick(payload.get("timeframe"), dlq.get("timeframe"))
        strategy_name = _pick(
            payload.get("strategy_name"), payload.get("strategy_id"), dlq.get("strategy_name")
        )
        score = _pick(payload.get("score"), dlq.get("score"))
        rank = _pick(payload.get("rank"), dlq.get("rank"))
        account_risk_pct = _pick(payload.get("account_risk_pct"), dlq.get("account_risk_pct"))
        account_risk_frac = _pick(payload.get("account_risk_frac"), dlq.get("account_risk_frac"))
        position_notional_pct = _pick(
            payload.get("position_notional_pct"), dlq.get("position_notional_pct")
        )
        channel = _pick(payload.get("channel"), dlq.get("channel"))
        tp_plan_display = _resolved_tp_display(payload) or _resolved_tp_display(dlq)
        close_reason = _pick(
            row.get("local_close_reason"),
            payload.get("close_reason"),
            dlq.get("close_reason"),
        )
        close_price = _pick(payload.get("close_price"), dlq.get("close_price"))
        from signalpilot.execution.entry_expiry import (
            is_confirmed_unfilled_expired,
            sanitize_unfilled_close_reason,
        )

        feed_row = dict(row)
        feed_row.setdefault("entry_filled", row.get("order_filled"))
        if is_confirmed_unfilled_expired(feed_row):
            close_reason = sanitize_unfilled_close_reason(close_reason)
            close_price = None
        entry_zone = payload.get("entry_zone") or dlq.get("entry_zone")
        tps_display = tp_plan_display
        if tps_display is None and tps:
            tps_display = " · ".join(format_compact_number(p) or str(p) for p in tps)
        leverage_display = None
        if leverage is not None and _as_number(leverage) != 0:
            # 0x means "not set / spot" upstream - showing "0×" just confuses users.
            lev_text = format_compact_number(leverage)
            leverage_display = f"{lev_text}×" if lev_text else None
        entry_zone_display = None
        if isinstance(entry_zone, dict) and (
            entry_zone.get("low") is not None or entry_zone.get("high") is not None
        ):
            low = format_compact_number(entry_zone.get("low")) or "—"
            high = format_compact_number(entry_zone.get("high")) or "—"
            entry_zone_display = f"{low} – {high}"
        cards.append(
            {
                "signal_id": row["signal_id"],
                "symbol": symbol,
                "side": side,
                "status": status,
                "outcome": outcome,
                "reason_code": reason_code,
                "last_seen_at": row.get("last_seen_at"),
                "first_seen_at": row.get("first_seen_at"),
                "icon_url": icon_url(symbol if isinstance(symbol, str) else None),
                "icon_slug": icon_slug(symbol if isinstance(symbol, str) else None),
                "entry": entry,
                "entry_display": format_compact_number(entry),
                "sl": sl,
                "sl_display": format_compact_number(sl),
                "tps": tps,
                "tps_display": tps_display,
                "leverage": leverage,
                "leverage_display": leverage_display,
                "qty": qty,
                "qty_display": format_compact_number(qty),
                "exchange": exchange,
                "market_type": market_type,
                "timeframe": timeframe,
                "strategy_name": strategy_name,
                "score": score,
                "score_display": format_compact_number(score),
                "rank": rank,
                "rank_display": format_compact_number(rank),
                "account_risk_pct": account_risk_pct,
                "account_risk_pct_display": format_compact_number(account_risk_pct),
                "account_risk_frac": account_risk_frac,
                "account_risk_frac_display": format_compact_number(account_risk_frac),
                "position_notional_pct": position_notional_pct,
                "position_notional_pct_display": format_compact_number(position_notional_pct),
                "channel": channel,
                "created_at": _pick(payload.get("created_at"), dlq.get("created_at")),
                "same_coin_count": same_coin.get(str(symbol), 1) if symbol else 1,
                "close_reason": close_reason,
                "close_price": close_price,
                "close_price_display": format_compact_number(close_price),
                "entry_zone_display": entry_zone_display,
                "order_status": _nonempty(row.get("order_status")),
                "pos_status": _nonempty(row.get("pos_status")),
                "queue_status": _nonempty(row.get("queue_status")),
            }
        )
    return cards


SIGNALS_PAGE_SIZE = 25


def build_signals_inbox_page(
    conn,
    *,
    page: int = 1,
    page_size: int = SIGNALS_PAGE_SIZE,
) -> dict[str, Any]:
    from signalpilot.gui.pagination import build_pager_context, page_bounds

    total = storage.count_processed_signals(conn)
    page, _pages, offset = page_bounds(page=page, page_size=page_size, total=total)
    cards = build_signal_cards(conn, limit=page_size, offset=offset)
    outcome_counts = storage.count_signal_feed_outcomes(conn)
    pager = build_pager_context(
        base_path="/system/signals",
        page=page,
        page_size=page_size,
        total=total,
    )
    return {
        "signal_cards": cards,
        "signal_outcome_counts": outcome_counts,
        **pager,
    }


def skip_reason_i18n_key(code: str | None) -> str:
    if not code:
        return "skip_reason_unknown"
    key = f"skip_reason_{code}"
    return key
