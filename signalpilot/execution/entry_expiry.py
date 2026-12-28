"""Entry deadline and unfilled-expiry helpers.

A resting limit stays live until the signal's ``entry_expires_at`` (Studio
4/6/12h), falling back to ``expires_at``. ``entry.unfilled_timeout_seconds`` is
only a fallback when the signal carries no deadline.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from signalpilot.signals.models import NormalizedSignal, entry_deadline
from signalpilot.storage import db as storage

UNFILLED_CLOSE_REASONS = frozenset(
    {
        "win",
        "loss",
        "won",
        "lost",
        "sl",
        "sl_hit",
        "stop",
        "stop_loss",
        "tp",
        "tp1",
        "tp1_hit",
        "tp2",
        "tp3",
        "tp_full",
        "take_profit",
    }
)


def parse_deadline(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        dt = raw
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _deadline_from_payload(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        signal = NormalizedSignal.model_validate_json(raw)
    except Exception:  # noqa: BLE001
        signal = None
    if signal is not None:
        deadline = entry_deadline(signal)
        if deadline is not None:
            return deadline
        nested = signal.raw if isinstance(signal.raw, dict) else {}
        return parse_deadline(
            nested.get("entry_expires_at")
            or nested.get("entryExpiresAt")
            or nested.get("entry_expiration")
            or nested.get("entryExpiration")
            or nested.get("expires_at")
            or nested.get("expiresAt")
        )
    return None


def deadline_for_signal_id(conn: Any, signal_id: str) -> datetime | None:
    """Prefer the poller-updated processed deadline; fall back to the queued payload."""
    stored = parse_deadline(storage.get_processed_entry_expires_at(conn, signal_id))
    if stored is not None:
        return stored
    return _deadline_from_payload(storage.latest_signal_payload(conn, signal_id))


def persist_signal_deadline(conn: Any, signal: NormalizedSignal) -> None:
    deadline = entry_deadline(signal)
    storage.set_processed_entry_expires_at(
        conn,
        signal.id,
        deadline.isoformat() if deadline is not None else None,
    )


def _positive(value: Any) -> bool:
    try:
        return float(value or 0.0) > 0.0
    except (TypeError, ValueError):
        return False


def has_fill_evidence(row: dict[str, Any]) -> bool:
    """True when local history shows the entry actually filled."""
    if row.get("filled_at"):
        return True
    if _positive(row.get("entry_filled")) or _positive(row.get("order_filled")):
        return True
    if _positive(row.get("pos_qty")):
        return True
    pos_status = str(row.get("pos_status") or "").lower()
    return pos_status in {"open", "closed", "unprotected", "protected", "partially_closed"}


def is_unfilled_row(row: dict[str, Any]) -> bool:
    return not has_fill_evidence(row)


def is_confirmed_unfilled_expired(row: dict[str, Any]) -> bool:
    reason = str(row.get("local_close_reason") or "").strip().lower()
    last = str(row.get("last_status") or "").lower()
    expired = reason == "entry_expired" or (
        last == "expired" and int(row.get("locally_closed") or 0)
    )
    return bool(expired and is_unfilled_row(row))


def sanitize_unfilled_close_reason(reason: Any) -> str | None:
    text = str(reason or "").strip()
    if not text:
        return None
    if text.lower().replace("-", "_").replace(" ", "_") in UNFILLED_CLOSE_REASONS:
        return "entry_expired"
    return text
