"""Verify venue stop orders cover open positions (not DB-only)."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from signalpilot.config import SafetyConfig
from signalpilot.execution.adapter_lock import adapter_order_lock
from signalpilot.execution.close_mirror import venue_abs_qty
from signalpilot.execution.guardian import repair_stop_if_missing
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

AlertFn = Callable[[str, str, str, str | None], None]
SleepFn = Callable[[float], None]


@dataclass
class VenueStopAuditResult:
    checked: int = 0
    repaired: list[str] | None = None
    repair_failed: list[str] | None = None
    skipped_unknown: list[str] | None = None

    def __post_init__(self) -> None:
        if self.repaired is None:
            self.repaired = []
        if self.repair_failed is None:
            self.repair_failed = []
        if self.skipped_unknown is None:
            self.skipped_unknown = []


def _effective_stop_price(
    conn: sqlite3.Connection,
    signal_id: str,
    *,
    entry_price: float | None,
    breakeven: bool,
    fallback: float | None,
) -> float | None:
    if breakeven and entry_price is not None and entry_price > 0:
        return float(entry_price)
    for row in storage.list_open_orders(conn):
        if str(row.get("signal_id") or "") != signal_id:
            continue
        if str(row.get("leg") or "").lower() != "sl":
            continue
        px = row.get("price")
        if px is not None and float(px) > 0:
            return float(px)
    return fallback


def _resolve_venue_symbol(adapter: Any, symbol: str) -> str:
    """Map signal/local symbol onto the venue scaled contract when needed."""
    try:
        markets = adapter.load_markets() if hasattr(adapter, "load_markets") else {}
    except Exception:
        markets = {}
    if isinstance(markets, dict) and symbol in markets:
        return symbol
    scaled_for = getattr(adapter, "scaled_contract_for", None)
    if not callable(scaled_for):
        return symbol
    try:
        mapping = scaled_for(symbol)
    except Exception:
        return symbol
    if not mapping:
        return symbol
    venue_sym, _factor = mapping
    return str(venue_sym or symbol)


def _is_sl_direction_stop(
    order: dict[str, Any],
    *,
    position_side: str,
    ref_price: float | None,
) -> bool:
    """True only for stop-loss direction (never take-profit / up-side closes)."""
    close_side = "sell" if position_side == "long" else "buy"
    if str(order.get("side") or "").lower() != close_side:
        return False
    stop_dir = str(order.get("stop") or "").strip().lower()
    if stop_dir in ("down", "up"):
        if position_side == "long":
            return stop_dir == "down"
        return stop_dir == "up"
    # No stop field: accept stopPrice on the losing side of entry/mark.
    raw_px = order.get("stopPrice")
    if raw_px is None:
        raw_px = order.get("stop_price")
    if raw_px is None or ref_price is None or ref_price <= 0:
        return False
    try:
        px = float(raw_px)
    except (TypeError, ValueError):
        return False
    if position_side == "long":
        return px < float(ref_price)
    return px > float(ref_price)


def _order_size_lots(order: dict[str, Any]) -> float:
    for key in ("size", "orderSize", "amount", "remaining"):
        if order.get(key) is not None:
            try:
                return abs(float(order[key]))
            except (TypeError, ValueError):
                continue
    return 0.0


def _venue_stop_qty_base(
    adapter: Any,
    symbol: str,
    side: str,
    position_qty: float,
    *,
    ref_price: float | None = None,
) -> float | None:
    """Sum SL-direction reduce-only stop size. None = UNKNOWN (fetch failed)."""
    _ = position_qty
    venue_sym = _resolve_venue_symbol(adapter, symbol)
    fetch_stops = getattr(adapter, "_fetch_open_stop_orders", None)
    if not callable(fetch_stops):
        try:
            orders = adapter.fetch_open_orders(venue_sym)
        except Exception as exc:  # noqa: BLE001
            logger.warning("venue stop list failed %s: %s", venue_sym, exc)
            return None
        total = 0.0
        for o in orders:
            if not isinstance(o, dict):
                continue
            if o.get("reduceOnly") is False and not o.get("stop") and o.get("stopPrice") is None:
                continue
            if not _is_sl_direction_stop(o, position_side=side, ref_price=ref_price):
                continue
            total += _order_size_lots(o)
        return total
    try:
        rows = fetch_stops(venue_sym)
    except Exception as exc:  # noqa: BLE001
        logger.warning("venue stop list failed %s: %s", venue_sym, exc)
        return None
    mult_fn = getattr(adapter, "_futures_multiplier", None)
    mult = 1.0
    if callable(mult_fn):
        try:
            mult = float(mult_fn(venue_sym))
        except Exception:
            mult = 1.0
    total_lots = 0.0
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        st = str(raw.get("status") or "untriggered").lower()
        if st in ("done", "cancelled", "canceled", "triggered", "filled", "closed"):
            continue
        if not _is_sl_direction_stop(raw, position_side=side, ref_price=ref_price):
            continue
        total_lots += _order_size_lots(raw)
    return total_lots * mult if mult > 0 else total_lots


def venue_stop_covers_position(
    adapter: Any,
    *,
    symbol: str,
    side: str,
    position_qty: float,
    tolerance: float,
    ref_price: float | None = None,
) -> bool | None:
    """True/False when known; None when the venue stop list could not be fetched."""
    if position_qty <= tolerance:
        return True
    covered = _venue_stop_qty_base(
        adapter, symbol, side, position_qty, ref_price=ref_price
    )
    if covered is None:
        return None
    return covered + tolerance >= position_qty


_STOP_DEAD_STATUSES = frozenset(
    {
        "done",
        "cancelled",
        "canceled",
        "triggered",
        "filled",
        "closed",
        "rejected",
        "expired",
    }
)


def _db_open_sl_covers_via_client_oid(
    conn: sqlite3.Connection,
    adapter: Any,
    *,
    signal_id: str,
    symbol: str,
    side: str,
    position_qty: float,
    tolerance: float,
) -> bool | None:
    """True when a DB open SL is still live on the venue by clientOid.

    KuCoin's stop list is eventually consistent: a just-placed SL may be absent
    from the list while ``fetch_order(..., client_order_id=...)`` already sees it.
    None = lookup error (treat as UNKNOWN — do not repair). False = no live cover.
    """
    if position_qty <= tolerance:
        return True
    close_side = "sell" if side == "long" else "buy"
    venue_sym = _resolve_venue_symbol(adapter, symbol)
    total = 0.0
    for row in storage.list_open_orders(conn):
        if str(row.get("signal_id") or "") != signal_id:
            continue
        if str(row.get("leg") or "").lower() != "sl":
            continue
        cid = str(row.get("client_order_id") or "").strip()
        if not cid:
            continue
        try:
            remote = adapter.fetch_order("", venue_sym, client_order_id=cid)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "clientOid stop lookup failed signal=%s cid=%s: %s",
                signal_id,
                cid,
                exc,
            )
            return None
        if not isinstance(remote, dict) or not remote:
            continue
        st = str(remote.get("status") or "untriggered").lower()
        if st in _STOP_DEAD_STATUSES:
            continue
        remote_side = str(remote.get("side") or row.get("side") or "").lower()
        if remote_side != close_side:
            continue
        qty = _order_size_lots(remote)
        if qty <= 0:
            try:
                qty = abs(float(row.get("qty") or 0.0))
            except (TypeError, ValueError):
                qty = 0.0
        total += qty
    return total + tolerance >= position_qty and total > 0


def _stop_coverage_or_client_oid(
    conn: sqlite3.Connection,
    adapter: Any,
    *,
    signal_id: str,
    symbol: str,
    side: str,
    position_qty: float,
    tolerance: float,
    ref_price: float | None = None,
) -> bool | None:
    """List coverage first; on confirmed miss, fall back to DB SL clientOid lookup."""
    live = venue_stop_covers_position(
        adapter,
        symbol=symbol,
        side=side,
        position_qty=position_qty,
        tolerance=tolerance,
        ref_price=ref_price,
    )
    if live is not False:
        return live
    return _db_open_sl_covers_via_client_oid(
        conn,
        adapter,
        signal_id=signal_id,
        symbol=symbol,
        side=side,
        position_qty=position_qty,
        tolerance=tolerance,
    )


def _order_age_seconds(row: dict[str, Any], *, now: float | None = None) -> float | None:
    raw = row.get("created_at")
    if not raw:
        return None
    try:
        created = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    clock = time.time() if now is None else float(now)
    return max(0.0, clock - created.timestamp())


def _entry_still_placing(
    conn: sqlite3.Connection,
    signal_id: str,
    *,
    grace_seconds: float,
    now: float | None = None,
) -> bool:
    """True only while an open entry for ``signal_id`` is younger than ``grace_seconds``.

    A resting/partial limit entry must not block venue-stop repair for the whole
    ``entry.unfilled_timeout_seconds`` window. After the short grace, audit may
    place/repair an SL that covers the current venue position size.
    """
    grace = max(0.0, float(grace_seconds))
    for row in storage.list_open_orders(conn):
        if str(row.get("signal_id") or "") != signal_id:
            continue
        leg = str(row.get("leg") or "").lower()
        if leg != "entry" and not leg.startswith("entry"):
            continue
        age = _order_age_seconds(row, now=now)
        if age is None:
            # Missing timestamp: treat as still inside grace (fail closed on race).
            return True
        if age < grace:
            return True
    return False


def _audit_position_qty(
    adapter: Any,
    *,
    symbol: str,
    db_qty: float,
) -> float | None:
    """Prefer venue size. None = skip this cycle (flat or fetch failed).

    DB qty is only a fallback when the adapter has no ``fetch_position``.
    """
    venue_sym = _resolve_venue_symbol(adapter, symbol)
    fetch_pos = getattr(adapter, "fetch_position", None)
    if not callable(fetch_pos):
        return db_qty if db_qty > 0 else None
    try:
        remote = fetch_pos(venue_sym)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "venue position fetch failed %s: %s; skipping stop audit this cycle",
            venue_sym,
            exc,
        )
        return None
    abs_qty = venue_abs_qty(remote)
    if abs_qty is None:
        # Ambiguous shape — fall back to DB rather than inventing flat.
        return db_qty if db_qty > 0 else None
    if abs_qty <= 0:
        return None
    return float(abs_qty)


def _repair_streak_map(manager: Any) -> dict[str, int]:
    streak = getattr(manager, "_venue_stop_repair_streak", None)
    if not isinstance(streak, dict):
        streak = {}
        manager._venue_stop_repair_streak = streak
    return streak


def verify_position_stop_on_venue(
    conn: sqlite3.Connection,
    adapter: Any,
    *,
    safety: SafetyConfig,
    signal_id: str,
    symbol: str,
    side: str,
    position_qty: float,
    stop_price: float,
    info: Any | None,
    tol: float,
    ref_price: float | None = None,
) -> bool:
    if not safety.venue_stop_audit:
        return True
    covered = venue_stop_covers_position(
        adapter,
        symbol=symbol,
        side=side,
        position_qty=position_qty,
        tolerance=tol,
        ref_price=ref_price if ref_price is not None else stop_price,
    )
    if covered is True:
        return True
    if covered is None:
        logger.warning(
            "venue stop coverage UNKNOWN for %s; skipping repair this cycle", signal_id
        )
        return False
    if _entry_still_placing(
        conn, signal_id, grace_seconds=float(safety.entry_grace_seconds)
    ):
        logger.warning(
            "skip stop repair while entry still in grace signal=%s grace=%.0fs",
            signal_id,
            float(safety.entry_grace_seconds),
        )
        return False
    with adapter_order_lock():
        covered = venue_stop_covers_position(
            adapter,
            symbol=symbol,
            side=side,
            position_qty=position_qty,
            tolerance=tol,
            ref_price=ref_price if ref_price is not None else stop_price,
        )
        if covered is True:
            return True
        if covered is None:
            logger.warning(
                "venue stop coverage UNKNOWN for %s on re-check; skipping repair", signal_id
            )
            return False
        return repair_stop_if_missing(
            conn,
            adapter,
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            qty=position_qty,
            stop_price=stop_price,
            info=info,
        )


def run_venue_stop_audit_cycle(
    conn: sqlite3.Connection,
    manager: Any,
    *,
    alert: AlertFn | None = None,
) -> VenueStopAuditResult:
    """One reconciler-cycle pass: venue stop truth for every open position."""
    from signalpilot.notify import templates as tpl
    from signalpilot.notify.telegram_lang import alert_lang_for_config

    cfg = manager.config
    safety = cfg.safety
    result = VenueStopAuditResult()
    if not safety.venue_stop_audit:
        return result
    lang = alert_lang_for_config(cfg)
    adapter = manager.adapter
    repair_streak = _repair_streak_map(manager)

    for pos in storage.list_open_positions(conn):
        signal_id = str(pos.get("signal_id") or "")
        symbol = str(pos.get("symbol") or "")
        side = str(pos.get("side") or "")
        db_qty = float(pos.get("qty") or 0.0)
        if not signal_id or not symbol or db_qty <= 0:
            continue
        qty = _audit_position_qty(adapter, symbol=symbol, db_qty=db_qty)
        if qty is None:
            # Venue flat or unusable — reset streak; do not repair.
            repair_streak[signal_id] = 0
            continue
        result.checked += 1
        tol = 1e-9
        if hasattr(manager, "reconciler"):
            tol = manager.reconciler._lot_tolerance(symbol)  # type: ignore[attr-defined]
        breakeven = False
        book_pos = manager.sizer.book.get(signal_id)
        if book_pos is not None:
            breakeven = bool(book_pos.breakeven)
        entry_px = float(pos.get("entry_price") or 0.0) or None
        stop_px = _effective_stop_price(
            conn,
            signal_id,
            entry_price=entry_px,
            breakeven=breakeven,
            fallback=None,
        )
        if stop_px is None:
            continue
        ref_price = entry_px or stop_px
        live = _stop_coverage_or_client_oid(
            conn,
            adapter,
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            position_qty=qty,
            tolerance=tol,
            ref_price=ref_price,
        )
        if live is None:
            logger.warning(
                "venue stop audit UNKNOWN for %s (%s); skipping repair this cycle",
                signal_id,
                symbol,
            )
            result.skipped_unknown.append(signal_id)
            continue
        if live:
            repair_streak[signal_id] = 0
            continue
        if _entry_still_placing(
            conn, signal_id, grace_seconds=float(safety.entry_grace_seconds)
        ):
            logger.warning(
                "skip stop repair while entry still in grace signal=%s grace=%.0fs",
                signal_id,
                float(safety.entry_grace_seconds),
            )
            continue
        info = None
        if hasattr(manager, "_market_info"):
            info = manager._market_info(symbol, required=False)
        ok = False
        with adapter_order_lock():
            live = _stop_coverage_or_client_oid(
                conn,
                adapter,
                signal_id=signal_id,
                symbol=symbol,
                side=side,
                position_qty=qty,
                tolerance=tol,
                ref_price=ref_price,
            )
            if live is None:
                logger.warning(
                    "venue stop audit UNKNOWN on re-check for %s; skipping repair",
                    signal_id,
                )
                result.skipped_unknown.append(signal_id)
                continue
            if live:
                repair_streak[signal_id] = 0
                continue
            ok = repair_stop_if_missing(
                conn,
                adapter,
                signal_id=signal_id,
                symbol=symbol,
                side=side,
                qty=qty,
                stop_price=stop_px,
                info=info,
            )
        if ok:
            result.repaired.append(signal_id)
            repair_streak[signal_id] = 0
            if alert is not None:
                text = tpl.render_stop_repaired(signal_id=signal_id, symbol=symbol, lang=lang)
                alert("stop_repaired", signal_id, text, extra="venue_truth")
            continue
        streak = int(repair_streak.get(signal_id, 0)) + 1
        repair_streak[signal_id] = streak
        result.repair_failed.append(signal_id)
        if alert is not None:
            text = tpl.render_stop_repair_failed(signal_id=signal_id, symbol=symbol, lang=lang)
            alert("stop_repair_failed", signal_id, text, extra="venue_truth")
        if streak >= 2:
            from signalpilot.execution.safety.circuit_breaker import (
                maybe_trip_circuit_breaker,
                record_circuit_failure,
            )

            n = record_circuit_failure(conn, safety=safety, kind="stop_repair_failed")
            maybe_trip_circuit_breaker(
                conn,
                cfg,
                failure_count=n,
                alert=getattr(manager, "trade_alerts", None) and manager.trade_alerts.alert,
            )
            if alert is not None:
                text = tpl.render_stop_repair_critical(
                    signal_id=signal_id, symbol=symbol, lang=lang
                )
                alert("stop_repair_critical", signal_id, text, extra="circuit_breaker")
    return result


def post_fill_stop_verification(
    conn: sqlite3.Connection,
    manager: Any,
    *,
    signal_id: str,
    symbol: str,
    side: str,
    qty: float,
    stop_price: float,
    retry_once: bool = True,
    sleep_fn: SleepFn | None = None,
    retry_delay_s: float = 1.0,
) -> bool:
    """After entry fill + SL placement: confirm the stop exists on the venue.

    UNKNOWN coverage never triggers a blind duplicate placement. Retries once after a
    short sleep, then alerts. Confirmed missing waits ``retry_delay_s`` and re-checks
    (list + DB SL clientOid) once before repairing under the adapter lock — and never
    while an entry for the signal is still placing.
    """
    cfg = manager.config
    if not cfg.safety.venue_stop_audit:
        return True
    tol = 1e-9
    if hasattr(manager, "reconciler"):
        tol = manager.reconciler._lot_tolerance(symbol)  # type: ignore[attr-defined]
    sleep = sleep_fn or time.sleep
    ref_price = stop_price if stop_price > 0 else None

    def _covered() -> bool | None:
        return _stop_coverage_or_client_oid(
            conn,
            manager.adapter,
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            position_qty=qty,
            tolerance=tol,
            ref_price=ref_price,
        )

    def _alert_unverified() -> None:
        alerts = getattr(manager, "trade_alerts", None)
        if alerts is None or not hasattr(alerts, "alert"):
            return
        try:
            from signalpilot.notify import templates as tpl
            from signalpilot.notify.telegram_lang import alert_lang_for_config

            lang = alert_lang_for_config(cfg)
            text = tpl.render_stop_repair_failed(
                signal_id=signal_id, symbol=symbol, lang=lang
            )
            alerts.alert("stop_unverified", signal_id, text, extra="venue_truth_unknown")
        except Exception as exc:  # noqa: BLE001
            logger.warning("post-fill stop alert failed: %s", exc)

    covered = _covered()
    if covered is True:
        return True
    if covered is None:
        if retry_once:
            sleep(float(retry_delay_s))
            covered = _covered()
            if covered is True:
                return True
        logger.warning(
            "post-fill stop coverage UNKNOWN for %s; not placing duplicate", signal_id
        )
        _alert_unverified()
        return False

    # Confirmed missing: wait once for stop-list lag, re-check, then repair under lock.
    if _entry_still_placing(
        conn, signal_id, grace_seconds=float(cfg.safety.entry_grace_seconds)
    ):
        logger.warning(
            "post-fill skip repair while entry still in grace signal=%s grace=%.0fs",
            signal_id,
            float(cfg.safety.entry_grace_seconds),
        )
        return False
    sleep(float(retry_delay_s))
    covered = _covered()
    if covered is True:
        return True
    if covered is None:
        logger.warning(
            "post-fill stop coverage UNKNOWN for %s after delay; not placing duplicate",
            signal_id,
        )
        _alert_unverified()
        return False
    info = (
        manager._market_info(symbol, required=False)
        if hasattr(manager, "_market_info")
        else None
    )
    with adapter_order_lock():
        covered = _covered()
        if covered is True:
            return True
        if covered is None:
            logger.warning(
                "post-fill stop coverage UNKNOWN for %s on re-check; not duplicating",
                signal_id,
            )
            _alert_unverified()
            return False
        ok = repair_stop_if_missing(
            conn,
            manager.adapter,
            signal_id=signal_id,
            symbol=symbol,
            side=side,
            qty=qty,
            stop_price=stop_price,
            info=info,
        )
    if ok:
        return True
    if retry_once:
        sleep(float(retry_delay_s))
        covered = _covered()
        if covered is True:
            return True
        if covered is None:
            _alert_unverified()
            return False
    return False
