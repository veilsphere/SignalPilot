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
from datetime import UTC, datetime
from typing import Any

from signalpilot.emergency.engine import EmergencyLevel
from signalpilot.execution.entry_retry import clear as clear_entry_recheck
from signalpilot.execution.idempotency import remember_order
from signalpilot.execution.near_entry import is_stop_or_tp_leg
from signalpilot.execution.order_status import local_order_status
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
        # Lookups that return nothing: back off per order instead of re-asking every tick.
        self._none_streak: dict[str, int] = {}
        self._skip_until: dict[str, float] = {}
        self._xcheck_at: dict[str, float] = {}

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
            cid = str(row["client_order_id"])
            if self._skip_until.get(cid, 0.0) > self._clock():
                continue
            report["lookups"] += 1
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
            leg = str(row.get("leg") or "").lower()
            if not remote:
                self._touch(row)
                ev = self._on_empty_lookup(row, leg)
                if ev:
                    report["events"].append(ev)
                continue
            self._none_streak.pop(cid, None)
            self._skip_until.pop(cid, None)
            if leg.startswith("entry"):
                ev = self._on_entry(row, remote)
            else:
                ev = self._on_protective(row, remote)
            if ev:
                report["events"].append(ev)
        report["events"].extend(self._expire_stale_entries(report))
        tick_pilot = getattr(self.manager, "pilot_myt40_tick", None)
        if callable(tick_pilot):
            for ev in tick_pilot():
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
        local_filled = float(row.get("filled") or 0.0)
        remote_filled = remote.get("filled")
        if remote_filled in (None, ""):
            filled = local_filled
        else:
            filled = max(float(remote_filled or 0.0), local_filled)
        avg = float(remote.get("average") or remote.get("price") or row.get("price") or 0.0)
        if status in _DONE and filled <= 0:
            status = "cancelled"  # KuCoin reports cancelled orders as "done" with no fill
        local_status = status if status in _GONE or status in _DONE else "open"
        self._touch(row, status=local_status, filled=filled)
        if filled > 0:
            if status in _DONE or status in _GONE:
                # Order is final: only what filled is at risk (releases the unfilled rest).
                self.manager.shrink_book_to_fill(sid, filled)
            result = self.manager.protect_entry_fill(sid, sym, filled, avg)
            if result.get("reason") == "no_new_fill":
                return None
            return ("entry_fill", sid)
        if status in _GONE:
            pos = storage.get_position(self.conn, sid)
            if storage.is_position_open(pos):
                return ("entry_gone", sid)
            due, age = self._entry_should_expire(row, sid)
            if due:
                self._finalize_unfilled_entry_expired(sid, row, age=age, filled=0.0)
                return ("entry_expired", sid)
            self.manager.sizer.close(sid)
            self.manager._symbol_by_signal.pop(sid, None)
            return ("entry_gone", sid)
        return None

    # -- SL / TP ----------------------------------------------------------------------

    def _on_empty_lookup(self, row: dict[str, Any], leg: str) -> tuple[str, str] | None:
        """The venue returned nothing for this order. Never a state change by itself:
        back off, and for SL/TP only after repeated misses confirm against the venue's
        open-order lists (active + untriggered stop orders) at most every 10 minutes."""
        cid = str(row["client_order_id"])
        n = self._none_streak.get(cid, 0) + 1
        self._none_streak[cid] = n
        now = self._clock()
        self._skip_until[cid] = now + min(self.interval_s * (2**n), 600.0)
        if leg.startswith("entry") or n < 3 or now - self._xcheck_at.get(cid, -1e9) < 600.0:
            return None
        self._xcheck_at[cid] = now
        sym = row.get("symbol")
        lister = getattr(self.adapter, "fetch_open_orders", None)
        if not callable(lister):
            return None
        try:
            open_now = lister(sym) if sym else lister()
        except Exception as exc:  # noqa: BLE001
            logger.warning("fill monitor open-orders cross-check failed: %s", exc)
            return None
        xid = str(row.get("exchange_order_id") or "")
        for o in open_now or []:
            if str(o.get("clientOrderId") or o.get("clientOid") or "") == cid or (
                xid and str(o.get("id") or "") == xid
            ):
                return None  # still resting on the venue; the by-id lookup is just unreliable
        storage.append_risk_audit(
            self.conn, action="protective_order_not_found", detail=f"order={cid} leg={leg}"
        )
        return self._on_protective(row, {"status": "cancelled", "filled": 0.0})

    def _venue_view(self, symbol: str) -> tuple[float, float] | None:
        """(venue position size, sum of local open sizes on this symbol), or None when it
        cannot be read or local positions on the symbol point in opposite directions."""
        same = [p for p in storage.list_open_positions(self.conn) if str(p.get("symbol")) == symbol]
        if len({str(p.get("side")) for p in same}) > 1:
            return None
        try:
            remote = self.adapter.fetch_position(symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("fill monitor fetch_position %s failed: %s", symbol, exc)
            return None
        venue = abs(float(remote.get("contracts") or remote.get("size") or 0.0)) if remote else 0.0
        return venue, sum(float(p.get("qty") or 0.0) for p in same)

    def _on_protective(self, row: dict[str, Any], remote: dict[str, Any]) -> tuple[str, str] | None:
        """One signal's SL/TP is final on the venue. Handled per signal, also when several
        signals share a (netted) symbol: the order's own fill size is the evidence."""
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
        order_fill = float(remote.get("filled") or 0.0) if status in _DONE else 0.0
        view = self._venue_view(sym)
        if view is None:
            self._touch(row)  # cannot read the venue / ambiguous; retry later
            return None
        venue_total, local_total = view
        local_st = local_order_status(status, filled=order_fill)
        kept_fill = order_fill if order_fill > 0 else row.get("filled")
        self._touch(row, status=local_st, filled=kept_fill)
        solo = abs(local_total - before) <= max(
            1e-9, before * 1e-9
        )  # only this signal on the symbol
        if order_fill > 0:
            # Executed: this signal's position shrinks by exactly the order's fill.
            after = max(0.0, before - order_fill)
            if solo:
                # One signal on the symbol: the venue may know of more closes, but a lagging
                # position read must not hide a fill the order itself proves.
                after = min(after, venue_total)
            if after <= 1e-12:
                if leg == "sl":
                    self._alert_sl_hit(sid, sym, pos, float(row.get("price") or 0.0), order_fill)
                return self._flat_on_venue(sid, sym, pos, reason=leg)
        else:
            # Gone without a fill (cancelled / expired / removed by hand).
            if venue_total <= 1e-12:
                sibling = self._resolve_sibling_fill_before_flat(
                    sid, sym, pos, exclude_cid=str(row["client_order_id"])
                )
                if sibling is not None:
                    return sibling
                return self._flat_on_venue(sid, sym, pos, reason="venue_flat_unknown")
            after = before
        if leg == "sl":
            stop_px = float(row.get("price") or 0.0)
            return self._stop_missing(sid, sym, pos, min(after, venue_total), stop_px)
        idx = _tp_index(leg)
        if idx is not None and order_fill > 0 and after < before - 1e-12:
            storage.upsert_position(
                self.conn,
                signal_id=sid,
                symbol=sym,
                side=pos.get("side"),
                qty=after,
                entry_price=pos.get("entry_price"),
                status="open",
                has_stop=bool(pos.get("has_stop")),
            )
            self.manager.on_tp_executed(
                sid, idx, filled_qty=before - after, position_qty_before=before
            )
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
        storage.mark_signal_locally_closed(self.conn, sid)
        storage.append_risk_audit(
            self.conn, action="venue_flat", detail=f"signal={sid} via={reason}"
        )
        self.manager._trade_alert_position_closed(sid, sym, pos, reason=reason)
        return ("closed_on_venue", sid)

    def _sibling_protective_rows(self, signal_id: str, *, exclude_cid: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in storage.list_open_orders(self.conn):
            if str(row.get("signal_id") or "") != signal_id:
                continue
            if str(row.get("client_order_id") or "") == exclude_cid:
                continue
            leg = str(row.get("leg") or "").lower()
            if is_stop_or_tp_leg(leg):
                out.append(row)
        return out

    def _resolve_sibling_fill_before_flat(
        self,
        sid: str,
        sym: str,
        pos: dict[str, Any],
        *,
        exclude_cid: str,
    ) -> tuple[str, str] | None:
        """When the venue is flat but this leg shows no fill, check open SL/TP siblings."""
        for sib in self._sibling_protective_rows(sid, exclude_cid=exclude_cid):
            cid = str(sib["client_order_id"])
            try:
                remote = self.adapter.fetch_order(
                    str(sib.get("exchange_order_id") or ""),
                    sib.get("symbol") or sym,
                    client_order_id=cid,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("fill monitor sibling lookup %s failed: %s", cid, exc)
                continue
            if not remote:
                continue
            st = str(remote.get("status") or "").lower()
            if st not in _DONE:
                continue
            sib_fill = float(remote.get("filled") or 0.0)
            if sib_fill <= 0:
                continue
            leg = str(sib.get("leg") or "").lower()
            self._touch(sib, status="closed", filled=sib_fill)
            before = float(pos.get("qty") or 0.0)
            after = max(0.0, before - sib_fill)
            idx = _tp_index(leg)
            if idx is not None:
                if after > 1e-12:
                    storage.upsert_position(
                        self.conn,
                        signal_id=sid,
                        symbol=sym,
                        side=pos.get("side"),
                        qty=after,
                        entry_price=pos.get("entry_price"),
                        status="open",
                        has_stop=bool(pos.get("has_stop")),
                    )
                self.manager.on_tp_executed(
                    sid, idx, filled_qty=sib_fill, position_qty_before=before
                )
                if after <= 1e-12:
                    return self._flat_on_venue(sid, sym, pos, reason=leg)
                return ("tp_fill", sid)
            if leg == "sl":
                self._alert_sl_hit(sid, sym, pos, float(sib.get("price") or 0.0), sib_fill)
                return self._flat_on_venue(sid, sym, pos, reason="sl")
        return None

    def _alert_sl_hit(
        self, sid: str, sym: str, pos: dict[str, Any], price: float, qty: float
    ) -> None:
        alerts = getattr(self.manager, "trade_alerts", None)
        if alerts is None:
            return
        side = str(pos.get("side") or "")
        try:
            alerts.sl_hit(signal_id=sid, symbol=sym, side=side, qty=qty, price=price or None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("trade alert sl_hit failed signal=%s: %s", sid, exc)

    def _order_age_seconds(self, row: dict[str, Any]) -> float | None:
        raw = row.get("created_at")
        if not raw:
            return None
        try:
            created = datetime.fromisoformat(str(raw))
        except ValueError:
            return None
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return (datetime.now(UTC) - created).total_seconds()

    def _entry_should_expire(self, row: dict[str, Any], sid: str) -> tuple[bool, float | None]:
        """True when the signal deadline has passed, or the fallback timeout elapsed.

        ``unfilled_timeout_seconds`` never shortens a Studio ``entry_expires_at`` /
        ``expires_at`` window. It applies only when the signal has no deadline.
        """
        from signalpilot.execution.entry_expiry import deadline_for_signal_id

        age = self._order_age_seconds(row)
        deadline = deadline_for_signal_id(self.conn, sid)
        if deadline is not None:
            return datetime.now(UTC) >= deadline, age
        timeout = int(getattr(self.manager.config.entry, "unfilled_timeout_seconds", 0) or 0)
        if timeout <= 0 or age is None:
            return False, age
        return age >= timeout, age

    def _confirm_entry_after_cancel(
        self, row: dict[str, Any], *, cid: str, sym: Any
    ) -> dict[str, Any] | None:
        """Re-read the venue after cancel. None means unknown — do not treat as unfilled."""
        try:
            remote = self.adapter.fetch_order(
                str(row.get("exchange_order_id") or ""),
                sym,
                client_order_id=cid,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("entry expiry confirm %s failed: %s", cid, exc)
            return None
        if not remote:
            return None
        return remote

    def _expire_stale_entries(self, report: dict[str, Any]) -> list[tuple[str, str]]:
        if not self.adapter.supports_client_order_id():
            return []
        from signalpilot.execution.adapter_lock import adapter_order_lock

        events: list[tuple[str, str]] = []
        for row in list(storage.list_open_orders(self.conn)):
            leg = str(row.get("leg") or "").lower()
            if not leg.startswith("entry"):
                continue
            sid = str(row.get("signal_id") or "")
            if not sid:
                continue
            due, age = self._entry_should_expire(row, sid)
            if not due:
                continue
            qty = float(row.get("qty") or 0.0)
            local_filled = float(row.get("filled") or 0.0)
            if qty > 0 and local_filled >= qty - 1e-12:
                continue
            if report["lookups"] >= self.max_lookups:
                break
            cid = str(row["client_order_id"])
            sym = row.get("symbol")
            report["lookups"] += 1
            try:
                remote = self.adapter.fetch_order(
                    str(row.get("exchange_order_id") or ""), sym, client_order_id=cid
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("entry expiry lookup %s failed: %s", cid, exc)
                continue
            if remote is None:
                continue
            filled = float(remote.get("filled") or local_filled)
            st = str(remote.get("status") or "").lower()
            if qty > 0 and filled >= qty - 1e-12 and st in _DONE:
                continue
            if st not in _GONE:
                try:
                    with adapter_order_lock():
                        self.adapter.cancel_order(
                            str(row.get("exchange_order_id") or ""),
                            sym,
                            client_order_id=cid,
                            stop=False,
                        )
                except Exception as exc:  # noqa: BLE001
                    # Never mark it cancelled locally while it may still rest on the venue.
                    logger.warning("entry expiry cancel %s failed: %s", cid, exc)
                    continue
                confirmed = self._confirm_entry_after_cancel(row, cid=cid, sym=sym)
                if confirmed is None:
                    continue
                remote = confirmed
                confirm_filled = remote.get("filled")
                if confirm_filled in (None, "") or float(confirm_filled or 0.0) <= 0:
                    filled = max(filled, local_filled)
                else:
                    filled = max(float(confirm_filled), filled, local_filled)
                st = str(remote.get("status") or "").lower()
                if st not in _GONE and st not in _DONE:
                    continue
            if filled > 0:
                avg = float(
                    (remote or {}).get("average")
                    or (remote or {}).get("price")
                    or row.get("price")
                    or 0.0
                )
                self.manager.shrink_book_to_fill(sid, filled)
                self.manager.protect_entry_fill(sid, str(sym or ""), filled, avg)
                clear_entry_recheck(self.conn, sid)
                remember_order(
                    self.conn,
                    client_order_id=cid,
                    exchange_order_id=row.get("exchange_order_id"),
                    signal_id=sid,
                    leg=row.get("leg") or "entry",
                    symbol=sym,
                    side=row.get("side"),
                    status="cancelled",
                    qty=row.get("qty"),
                    filled=filled,
                    price=row.get("price"),
                )
            else:
                pos = storage.get_position(self.conn, sid)
                if storage.is_position_open(pos):
                    continue
                self._finalize_unfilled_entry_expired(sid, row, age=age, filled=0.0)
                events.append(("entry_expired", sid))
        return events

    def _finalize_unfilled_entry_expired(
        self,
        sid: str,
        row: dict[str, Any],
        *,
        age: float | None,
        filled: float,
    ) -> None:
        self.manager.sizer.close(sid)
        self.manager._symbol_by_signal.pop(sid, None)
        storage.mark_entry_expired_unfilled(self.conn, sid)
        try:
            from signalpilot.feedback.mtb import record_event

            record_event(
                self.conn,
                "ENTRY_EXPIRED",
                {
                    "signal_id": sid,
                    "event_type": "ENTRY_EXPIRED",
                    "filled": 0.0,
                    "filled_at": None,
                    "close_reason": "entry_expired",
                    "unfilled": True,
                    "expired_at": datetime.now(UTC).isoformat(),
                    "reason": "entry_expired",
                },
                execution_mode=self.manager.config.mode.value,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("ENTRY_EXPIRED feedback failed signal=%s: %s", sid, exc)
        clear_entry_recheck(self.conn, sid)
        remember_order(
            self.conn,
            client_order_id=str(row["client_order_id"]),
            exchange_order_id=row.get("exchange_order_id"),
            signal_id=sid,
            leg=row.get("leg") or "entry",
            symbol=row.get("symbol"),
            side=row.get("side"),
            status="cancelled",
            qty=row.get("qty"),
            filled=filled,
            price=row.get("price"),
        )
        storage.append_risk_audit(
            self.conn,
            action="entry_expired",
            detail=f"signal={sid} age_s={int(age or 0)} filled={filled}",
        )
        cfg = self.manager.config
        if cfg.notifications.trade_alerts:
            alerts = getattr(self.manager, "trade_alerts", None)
            if alerts is not None:
                from signalpilot.notify import templates as tpl
                from signalpilot.notify.telegram_lang import alert_lang_for_config

                lang = alert_lang_for_config(cfg)
                text = tpl.render_entry_skipped(
                    signal_id=sid,
                    symbol=row.get("symbol") or "?",
                    side=None,
                    reason=f"Entry order expired after {int(age or 0)}s",
                    reason_code="entry_expired",
                    lang=lang,
                )
                try:
                    alerts.alert("entry_skipped", sid, text, extra="entry_expired")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("entry_expired alert failed signal=%s: %s", sid, exc)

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
                info=self.manager._market_info(sym),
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
