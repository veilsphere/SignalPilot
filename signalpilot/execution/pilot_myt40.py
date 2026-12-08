"""MYT-40 pilot: auto breakeven protect + traded-through entry requote."""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime

from signalpilot.config import AppConfig
from signalpilot.execution.near_entry import (
    _resolve_stop,
    entry_reference_price,
    limit_traded_through,
    price_is_near_entry,
)
from signalpilot.signals.models import NormalizedSignal

AUTO_BE_AUDIT = "auto_be_protect"
ENTRY_REQUOTE_AUDIT = "entry_requoted"


def unrealized_profit_r(
    *,
    side: str,
    entry: float,
    mark: float,
    initial_sl: float,
) -> float | None:
    """Open PnL in units of initial stop distance (R). None when R is unknown."""
    if side not in ("long", "short") or entry <= 0 or mark <= 0:
        return None
    risk = abs(entry - initial_sl)
    if risk <= 0 or not math.isfinite(risk):
        return None
    profit = (mark - entry) if side == "long" else (entry - mark)
    return profit / risk


def stop_covers_breakeven(
    *,
    side: str,
    current_sl: float | None,
    be_price: float,
    tick: float,
) -> bool:
    """True when the working stop is already at or tighter than breakeven."""
    if current_sl is None:
        return False
    eps = max(tick, 1e-12 * max(1.0, abs(be_price)))
    if side == "long":
        return float(current_sl) >= float(be_price) - eps
    return float(current_sl) <= float(be_price) + eps


def auto_be_protect_ready(
    *,
    config: AppConfig,
    side: str,
    entry: float,
    mark: float,
    initial_sl: float | None,
    current_sl: float | None,
    be_price: float,
    tick: float,
    already_done: bool,
    breakeven_book: bool,
) -> tuple[bool, str | None]:
    if not config.sl.auto_be_protect_enabled:
        return False, "disabled"
    if already_done or breakeven_book:
        return False, "already_done"
    if initial_sl is None:
        return False, "no_initial_sl"
    r = unrealized_profit_r(
        side=side, entry=entry, mark=mark, initial_sl=float(initial_sl)
    )
    if r is None:
        return False, "no_r"
    threshold = float(config.sl.auto_be_protect_at_r)
    if r + 1e-12 < threshold:
        return False, "below_threshold"
    if stop_covers_breakeven(side=side, current_sl=current_sl, be_price=be_price, tick=tick):
        return False, "stop_already_be"
    return True, None


def requote_allowed(
    *,
    config: AppConfig,
    signal: NormalizedSignal,
    limit_price: float,
    mark: float,
    rate_limited: bool,
) -> tuple[bool, str | None]:
    if not config.entry.requote_traded_through_enabled:
        return False, "disabled"
    if rate_limited:
        return False, "rate_limited"
    if signal.side not in ("long", "short"):
        return False, "unknown_side"
    if not limit_traded_through(signal.side, limit_price, mark):
        return False, "not_traded_through"
    ok, reason = price_is_near_entry(
        signal,
        mark,
        max_slippage_pct=float(config.entry.max_slippage_pct),
        max_adverse_r=float(config.entry.max_adverse_r),
    )
    if not ok:
        return False, reason or "near_entry_block"
    ref = entry_reference_price(signal)
    stop = _resolve_stop(signal)
    if ref is None or stop is None:
        return False, "no_ref_or_stop"
    return True, None


def _parse_audit_time(raw: object) -> datetime | None:
    if not raw:
        return None
    try:
        created = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return created


def risk_audit_recent_for_signal(
    conn: sqlite3.Connection,
    action: str,
    signal_id: str,
    within_seconds: float,
    *,
    now: datetime | None = None,
) -> bool:
    """Whether ``action`` was logged for ``signal_id`` within the last N seconds."""
    if within_seconds <= 0:
        return False
    cur = conn.execute(
        "SELECT created_at FROM risk_audit WHERE action = ? AND detail LIKE ? "
        "ORDER BY id DESC LIMIT 1",
        (action, f"signal={signal_id}%"),
    )
    row = cur.fetchone()
    if row is None:
        return False
    created = _parse_audit_time(row[0])
    if created is None:
        return True
    current = now or datetime.now(UTC)
    return (current - created).total_seconds() < within_seconds


def auto_be_protect_done(conn: sqlite3.Connection, signal_id: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM risk_audit WHERE action = ? AND detail LIKE ? LIMIT 1",
        (AUTO_BE_AUDIT, f"signal={signal_id}%"),
    )
    return cur.fetchone() is not None