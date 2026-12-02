"""Low-rate watcher for fills that happen after an order was placed.

Without it, a resting LIMIT entry that fills later never got a stop-loss, and
TP / SL executions on the venue were never reflected locally.

API budget (KuCoin blocks bursts): at most ``max_lookups`` order lookups per
tick, ticks no closer than ``interval_s`` apart, oldest-checked rows first, and
the tick ends immediately on any rate-limit error. A failed or empty lookup is
never treated as a state change; it is simply retried on a later tick.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from signalpilot.emergency.engine import EmergencyLevel
from signalpilot.execution.idempotency import remember_order
from signalpilot.execution.near_entry import is_stop_or_tp_leg
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

_DONE = frozenset({"closed", "filled", "done"})
_GONE = frozenset({"cancelled", "canceled", "rejected", "expired"})
_LOCAL_OPEN = frozenset({"open", "partial", "new", "created"})


def _is_rate_limited(exc: BaseException) -> bool:
    try:
        from signalpilot.exchange.venue_error import parse_from_exception

        return bool(parse_from_exception(exc).is_rate_limited)
    except Exception:  # noqa: BLE001
        return "429" in str(exc)


def _tp_index(leg: str) -> int | None:
    leg = leg.lower()
    if leg.startswith("tp") and leg[2:].isdigit():
        return int(leg[2:])
    return None


class FillMonitor:
    def __init__(
        self,
        manager: Any,
        *,
        interval_s: float = 30.0,
        max_lookups: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.manager = manager
        self.interval_s = max(10.0, float(interval_s))
        self.max_lookups = max(1, int(max_lookups))
        self._clock = clock
        self._last_run: float | None = None

    @property
    def conn(self):  # type: ignore[no-untyped-def]
        return self.manager.conn

    @property
    def adapter(self):  # type: ignore[no-untyped-def]
        return self.manager.adapter

    def tick(self) -> dict[str, Any] | None:
        now = self._clock()
        if self._last_run is not None and now - self._last_run < self.interval_s:
            return None
        self._last_run = now
        try:
            return self.run_once()
        except Exception:  # noqa: BLE001 - never kill the poll loop
            logger.exception("fill monitor tick failed")
            return None

    # -- selection ------------------------------------------------------------------

    def _candidates(self) -> list[dict[str, Any]]:
        open_pos = {str(p["signal_id"]): p for p in storage.list_open_positions(self.conn)}
        entries: list[dict[str, Any]] = []
        protective: dict[str, list[dict[str, Any]]] = {}
        for row in storage.list_open_orders(self.conn):
            leg = str(row.get("leg") or "").lower()
            sid = str(row.get("signal_id") or "")
            if not sid:
                continue
            if leg.startswith("entry"):
                entries.append(row)
            elif is_stop_or_tp_leg(leg) and sid in open_pos:
                protective.setdefault(sid, []).append(row)
        rows = list(entries)
        for legs in protective.values():
            sl = [r for r in legs if str(r.get("leg")).lower() == "sl"]
            tps = sorted(
                (r for r in legs if _tp_index(str(r.get("leg"))) is not None),
                key=lambda r: _tp_index(str(r.get("leg"))) or 0,
            )
            rows.extend(sl[:1] + tps[:1])  # the stop + the next TP to fill
        rows.sort(key=lambda r: str(r.get("updated_at") or ""))
        return rows

    # -- main pass --------------------------------------------------------------------

    def run_once(self) -> dict[str, Any]:
        report: dict[str, Any] = {"lookups": 0, "events": []}
        if not self.adapter.supports_client_order_id():
            return report
        for row in self._candidates():
            if report["lookups"] >= self.max_lookups:
                break
            # Earlier handling in this pass may have closed/cancelled this row.
            fresh = storage.get_order_by_client_id(self.conn, str(row["client_order_id"]))
            if fresh is None or str(fresh.get("status") or "").lower() not in _LOCAL_OPEN:
                continue
            row = fresh
            report["lookups"] += 1
            cid = str(row["client_order_id"])
            try:
                remote = self.adapter.fetch_order(
                    str(row.get("exchange_order_id") or ""),
                    row.get("symbol"),
                    client_order_id=cid,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("fill monitor lookup %s failed: %s", cid, exc)
                if _is_rate_limited(exc):
                    report["events"].append(("rate_limited", cid))
                    break
                self._touch(row)
                continue
            if remote is None:
                self._touch(row)
                continue
            leg = str(row.get("leg") or "").lower()
            if leg.startswith("entry"):
                ev = self._on_entry(row, remote)
            else:
                ev = self._on_protective(row, remote)
            if ev:
                report["events"].append(ev)
        return report

    def _touch(self, row: dict[str, Any], **changes: Any) -> None:
        """Re-save a row (bumps updated_at so the next tick checks other rows first)."""
        remember_order(
            self.conn,
            client_order_id=str(row["client_order_id"]),
            exchange_order_id=row.get("exchange_order_id"),
            signal_id=row.get("signal_id"),
            leg=str(row.get("leg") or ""),
            symbol=row.get("symbol"),
            side=row.get("side"),
            status=changes.get("status", row.get("status")),
            qty=row.get("qty"),
            filled=changes.get("filled", row.get("filled")),
            price=row.get("price"),
        )

    # -- entries ----------------------------------------------------------------------

    def _on_entry(self, row: dict[str, Any], remote: dict[str, Any]) -> tuple[str, str] | None:
        sid = str(row["signal_id"])
        sym = str(row.get("symbol") or "")
        status = str(remote.get("status") or "").lower()
        filled = float(remote.get("filled") or 0.0)
        avg = float(remote.get("average") or remote.get("price") or row.get("price") or 0.0)
        if status in _DONE and filled <= 0:
            status = "cancelled"  # KuCoin reports cancelled orders as "done" with no fill
        local_status = status if status in _GONE or status in _DONE else "open"
        self._touch(row, status=local_status, filled=filled)
        if filled > 0:
            result = self.manager.protect_entry_fill(sid, sym, filled, avg)
            if result.get("reason") == "no_new_fill":
                return None
            return ("entry_fill", sid)
        if status in _GONE:
            pos = storage.get_position(self.conn, sid)
            if not storage.is_position_open(pos):
                self.manager.sizer.close(sid)
                self.manager._symbol_by_signal.pop(sid, None)
            return ("entry_gone", sid)
        return None

    # -- SL / TP ----------------------------------------------------------------------

    def _venue_position_qty(self, symbol: str, signal_id: str) -> float | None:
        """Venue size for this trade, or None when it cannot be attributed safely."""
        same_symbol = [
            p for p in storage.list_open_positions(self.conn) if str(p.get("symbol")) == symbol
        ]
        if len(same_symbol) != 1 or str(same_symbol[0]["signal_id"]) != signal_id:
            return None  # netted symbol: do not guess
        try:
            remote = self.adapter.fetch_position(symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("fill monitor fetch_position %s failed: %s", symbol, exc)
            return None
        if not remote:
            return 0.0
        return abs(float(remote.get("contracts") or remote.get("size") or 0.0))

    def _on_protective(self, row: dict[str, Any], remote: dict[str, Any]) -> tuple[str, str] | None:
        status = str(remote.get("status") or "").lower()
        if status not in _DONE and status not in _GONE:
            self._touch(row)
            return None
        sid = str(row["signal_id"])
        sym = str(row.get("symbol") or "")
        leg = str(row.get("leg") or "").lower()
        pos = storage.get_position(self.conn, sid)
        if not storage.is_position_open(pos):
            self._touch(row, status="cancelled")
            return None
        assert pos is not None
        before = float(pos.get("qty") or 0.0)
        venue_qty = self._venue_position_qty(sym, sid)
        if venue_qty is None:
            self._touch(row)  # cannot attribute; leave state alone, retry later
            return None
        self._touch(row, status="closed" if status in _DONE else "cancelled")
        if venue_qty <= 1e-12:
            return self._flat_on_venue(sid, sym, pos, reason=leg)
        if leg == "sl":
            # Stop is gone but the position is still live: alert and re-place it.
            stop_px = float(row.get("price") or 0.0)
            return self._stop_missing(sid, sym, pos, venue_qty, stop_px)
        idx = _tp_index(leg)
        if idx is not None and venue_qty < before - 1e-12:
            storage.upsert_position(
                self.conn,
                signal_id=sid,
                symbol=sym,
                side=pos.get("side"),
                qty=venue_qty,
                entry_price=pos.get("entry_price"),
                status="open",
                has_stop=bool(pos.get("has_stop")),
            )
            self.manager.on_tp_executed(sid, idx, filled_qty=before - venue_qty, position_qty_before=before)
            return ("tp_fill", sid)
        return None

    def _flat_on_venue(
        self, sid: str, sym: str, pos: dict[str, Any], *, reason: str
    ) -> tuple[str, str]:
        self.manager._cancel_signal_orders(sid, legs="protective")
        storage.upsert_position(
            self.conn,
            signal_id=sid,
            symbol=sym,
            side=pos.get("side"),
            qty=0.0,
            entry_price=pos.get("entry_price"),
            status="closed",
            has_stop=False,
        )
        self.manager.on_closed(sid)
        self.manager._symbol_by_signal.pop(sid, None)
        storage.append_risk_audit(self.conn, action="venue_flat", detail=f"signal={sid} via={reason}")
        return ("closed_on_venue", sid)

    def _stop_missing(
        self, sid: str, sym: str, pos: dict[str, Any], venue_qty: float, stop_px: float
    ) -> tuple[str, str]:
        from signalpilot.execution.guardian import repair_stop_if_missing

        ok = False
        if stop_px > 0 and pos.get("side") in ("long", "short"):
            ok = repair_stop_if_missing(
                self.conn,
                self.adapter,
                signal_id=sid,
                symbol=sym,
                side=str(pos["side"]),
                qty=venue_qty,
                stop_price=stop_px,
            )
        if not ok:
            storage.upsert_position(
                self.conn,
                signal_id=sid,
                symbol=sym,
                side=pos.get("side"),
                qty=venue_qty,
                entry_price=pos.get("entry_price"),
                status="open",
                has_stop=False,
            )
            self.manager.emergency.trigger(
                EmergencyLevel.level_1,
                reason="unprotected_position",
                detail=f"{sid} stop missing on venue",
                trigger_key=f"unprotected:{sid}",
            )
        storage.append_risk_audit(
            self.conn,
            action="stop_replaced" if ok else "stop_missing",
            detail=f"signal={sid} qty={venue_qty}",
        )
        return ("stop_replaced" if ok else "stop_missing", sid)
