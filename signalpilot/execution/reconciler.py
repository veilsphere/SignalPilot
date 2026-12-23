"""Periodic lifecycle reconciliation: missed entries, venue drift, protection gaps."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

from signalpilot.notify import templates as tpl
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

_LIVE_STATUSES = frozenset({"open", "partial"})
_OPEN_ORDER = frozenset({"open", "partial", "new", "created", "submitting"})


def _is_live_channel(signal: NormalizedSignal) -> bool:
    return signal.channel == "live"


def _has_open_entry(conn, signal_id: str) -> bool:
    for row in storage.list_open_orders(conn):
        if str(row.get("signal_id") or "") != signal_id:
            continue
        leg = str(row.get("leg") or "").lower()
        if leg != "entry" and not leg.startswith("entry"):
            continue
        st = str(row.get("status") or "").lower()
        if st in _OPEN_ORDER:
            return True
    return False


def _operator_closed(conn, signal_id: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM risk_audit
        WHERE action = 'operator_close'
          AND (detail = ? OR detail LIKE ?)
        LIMIT 1
        """,
        (signal_id, f"{signal_id} %"),
    ).fetchone()
    return row is not None


def _locally_closed(conn, signal_id: str) -> bool:
    from signalpilot.execution.close_mirror import is_site_closed

    if is_site_closed(conn, signal_id):
        return True
    pos = storage.get_position(conn, signal_id)
    if pos is not None and not storage.is_position_open(pos):
        return True
    proc = storage.get_processed(conn, signal_id)
    if proc is None:
        return False
    if proc.locally_closed:
        return True
    # Display/local flag — not site_status (site may still be open after our TP).
    return str(proc.last_status or "").lower() in ("closed", "cancelled", "expired")


def _site_closed(conn, signal_id: str) -> bool:
    """True when MTB itself reported a terminal status (not a local TP fill)."""
    from signalpilot.execution.close_mirror import is_site_closed

    if is_site_closed(conn, signal_id):
        return True
    proc = storage.get_processed(conn, signal_id)
    if proc is None:
        return False
    site = proc.site_status if proc.site_status is not None else proc.last_status
    return str(site or "").lower() in ("closed", "cancelled", "expired")


def _venue_qty(pos: dict[str, Any] | None) -> float:
    from signalpilot.execution.close_mirror import venue_abs_qty

    q = venue_abs_qty(pos)
    return 0.0 if q is None else float(q)


class LifecycleReconciler:
    def __init__(
        self,
        manager: Any,
        client: Any | None = None,
        *,
        interval_s: float = 300.0,
        clock: Any = time.monotonic,
    ) -> None:
        self.manager = manager
        self.client = client
        self.interval_s = max(60.0, float(interval_s))
        self._clock = clock
        self._last_run: float | None = None
        self.last_mtb_ok_at: str | None = None
        self.last_mtb_error: str | None = None
        self.consecutive_mtb_failures: int = 0
        self.reconciler_last_run_at: str | None = None
        self._mtb_alerted_down = False

    @property
    def conn(self):
        return self.manager.conn

    @property
    def enabled(self) -> bool:
        rc = getattr(self.manager.config, "reconciler", None)
        return bool(getattr(rc, "enabled", True))

    @property
    def reentry_enabled(self) -> bool:
        rc = getattr(self.manager.config, "reconciler", None)
        return bool(getattr(rc, "reentry", True))

    def _alert_lang(self) -> str:
        from signalpilot.notify.telegram_lang import alert_lang_for_config

        return alert_lang_for_config(self.manager.config)

    def tick(self) -> dict[str, Any] | None:
        if not self.enabled or self.client is None:
            return None
        now = self._clock()
        if self._last_run is not None and now - self._last_run < self.interval_s:
            return None
        self._last_run = now
        self.reconciler_last_run_at = datetime.now(UTC).isoformat()
        return self._run()

    def _run(self) -> dict[str, Any]:
        out: dict[str, Any] = {"actions": 0, "alerts": 0}
        signals, walk_ok = self._fetch_open_signals()
        lang = self._alert_lang()
        if not walk_ok:
            self.consecutive_mtb_failures += 1
            err = self.last_mtb_error or "mtb_walk_incomplete"
            if self.consecutive_mtb_failures >= 3:
                self._trade_alert(
                    "mtb_unreachable",
                    "reconciler",
                    tpl.render_mtb_unreachable(
                        failures=self.consecutive_mtb_failures, error=err, lang=lang
                    ),
                    extra="down",
                )
                self._mtb_alerted_down = True
            return out

        self.consecutive_mtb_failures = 0
        self.last_mtb_ok_at = datetime.now(UTC).isoformat()
        self.last_mtb_error = None
        if self._mtb_alerted_down:
            self._trade_alert(
                "mtb_unreachable",
                "reconciler",
                tpl.render_mtb_recovered(lang=lang),
                extra="recovered",
            )
            self._mtb_alerted_down = False

        prune = getattr(self.manager, "prune_stale_risk_reservations", None)
        if callable(prune):
            prune()

        cfg = self.manager.config
        mode = cfg.mode

        for signal in signals:
            if signal.status not in _LIVE_STATUSES or not _is_live_channel(signal):
                continue
            if _locally_closed(self.conn, signal.id):
                continue
            if storage.is_position_open(storage.get_position(self.conn, signal.id)):
                continue
            if _has_open_entry(self.conn, signal.id):
                continue
            filt = apply_filters(signal, cfg.signals, operator_mode=mode)
            if not filt.accepted:
                reason = filt.reason or "filtered"
                if self._entry_skip_already_alerted(signal.id):
                    continue
                self._trade_alert(
                    "missed_signal",
                    signal.id,
                    tpl.render_missed_signal(
                        signal_id=signal.id,
                        symbol=signal.symbol or "?",
                        reason=reason,
                        lang=lang,
                    ),
                    extra=reason,
                )
                out["alerts"] += 1
                continue
            venue_sig = self._venue_signal(signal)
            near = self.manager._near_entry_block_reason(
                venue_sig,
                self._symbol(venue_sig),
                follow=self.manager._follow_api(),
            )
            if near:
                # Waiting for price / past TP1 / sticky not-near is an entry skip,
                # not a "missed" signal. Manager already owns that alert path.
                continue
            if self.reentry_enabled and self.manager.state.value == "running":
                if self._sticky_skip_blocks_reentry(venue_sig):
                    continue
                storage.ensure_signal_payload(self.conn, venue_sig)
                result = self.manager.handle_signal_opened(venue_sig)
                if result.get("sticky_skip"):
                    continue
                storage.append_risk_audit(
                    self.conn,
                    action="reconciler_reentry",
                    detail=(
                        f"signal={signal.id} ok={result.get('ok')} "
                        f"reason={result.get('reason')}"
                    ),
                )
                out["actions"] += 1

        for pos in storage.list_open_positions(self.conn):
            sid = str(pos.get("signal_id") or "")
            sym = str(pos.get("symbol") or "")
            if not sid or not sym:
                continue
            try:
                remote = self.manager.adapter.fetch_position(sym)
            except Exception as exc:  # noqa: BLE001
                logger.debug("reconciler fetch_position %s failed: %s", sym, exc)
                continue
            venue = _venue_qty(remote)
            local = float(pos.get("qty") or 0.0)
            tol = self._lot_tolerance(sym)
            if venue <= 1e-12 and local > tol:
                self._trade_alert(
                    "position_mismatch",
                    sid,
                    tpl.render_position_mismatch(
                        signal_id=sid,
                        symbol=sym,
                        kind="venue_flat",
                        local_qty=local,
                        lang=lang,
                    ),
                    extra="venue_flat",
                )
                storage.append_risk_audit(
                    self.conn,
                    action="position_mismatch",
                    detail=f"signal={sid} kind=venue_flat local={local} venue=0",
                )
                out["alerts"] += 1
            elif local > 0 and abs(venue - local) > tol + 1e-9:
                self._trade_alert(
                    "position_mismatch",
                    sid,
                    tpl.render_position_mismatch(
                        signal_id=sid,
                        symbol=sym,
                        kind="qty_drift",
                        local_qty=local,
                        venue_qty=venue,
                        lang=lang,
                    ),
                    extra="qty_drift",
                )
                storage.append_risk_audit(
                    self.conn,
                    action="position_mismatch",
                    detail=f"signal={sid} kind=qty_drift local={local} venue={venue}",
                )
                out["alerts"] += 1
            if not self._has_sl_order(sid):
                self._trade_alert(
                    "unprotected_position",
                    sid,
                    tpl.render_unprotected_position(signal_id=sid, symbol=sym, lang=lang),
                    extra="no_sl",
                )
                out["alerts"] += 1

        for signal in signals:
            if signal.status not in _LIVE_STATUSES or not _is_live_channel(signal):
                continue
            if not _locally_closed(self.conn, signal.id):
                continue
            if _site_closed(self.conn, signal.id):
                continue
            if _operator_closed(self.conn, signal.id):
                continue
            pos = storage.get_position(self.conn, signal.id)
            if storage.is_position_open(pos):
                continue
            sym = self._symbol(signal) or (signal.symbol or "?")
            self._trade_alert(
                "venue_closed_site_open",
                signal.id,
                tpl.render_venue_closed_site_open(signal_id=signal.id, symbol=sym, lang=lang),
                extra="site_still_open",
            )
            out["alerts"] += 1

        out["stale_lookups"] = self._refresh_stale_held(seen_ids={s.id for s in signals})
        surplus = self.manager.retry_surplus_stop_cancels()
        if surplus:
            out["actions"] += int(surplus)
            out["surplus_sl_cancels"] = int(surplus)
        self._sweep_protective_orphans(lang, out)
        from signalpilot.execution.safety.circuit_breaker import maybe_auto_reset_circuit_breaker
        from signalpilot.execution.safety.venue_truth import run_venue_stop_audit_cycle

        maybe_auto_reset_circuit_breaker(
            self.conn,
            self.manager.config,
            alert=getattr(self.manager, "trade_alerts", None) and self.manager.trade_alerts.alert,
        )

        def _alert(kind: str, sid: str, text: str, extra: str | None) -> None:
            alerts = getattr(self.manager, "trade_alerts", None)
            if alerts is not None:
                try:
                    alerts.alert(kind, sid, text, extra=extra)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("venue_truth alert failed: %s", exc)

        audit = run_venue_stop_audit_cycle(self.conn, self.manager, alert=_alert)
        out["venue_stop_audit"] = audit.checked
        out["actions"] += len(audit.repaired or [])
        return out

    def _sticky_skip_blocks_reentry(self, signal: NormalizedSignal) -> bool:
        from signalpilot.execution.entry_reasons import (
            is_risk_or_sizing_skip,
            is_sticky_entry_skip,
        )

        proc = storage.get_processed(self.conn, signal.id)
        if proc is None or not proc.skip_reason:
            return False
        if not is_sticky_entry_skip(proc.skip_reason):
            return False
        if proc.skipped_raw_hash and proc.skipped_raw_hash != signal.raw_hash():
            return False
        if is_risk_or_sizing_skip(proc.skip_reason):
            allowed = getattr(self.manager, "_risk_reconsider_allowed", None)
            if callable(allowed) and allowed(signal):
                return False
        return True

    def _entry_skip_already_alerted(self, signal_id: str) -> bool:
        alerts = getattr(self.manager, "trade_alerts", None)
        outbox = getattr(alerts, "_outbox", None) if alerts is not None else None
        if outbox is None:
            return False
        return outbox.entry_skipped_alert_sent(signal_id)

    def _signal_for_client_order(self, client_order_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT signal_id FROM orders WHERE client_order_id = ? LIMIT 1",
            (client_order_id,),
        ).fetchone()
        if row is None:
            return None
        sid = str(row[0] or "").strip()
        return sid or None

    def _signal_has_live_exposure(self, signal_id: str) -> bool:
        if _has_open_entry(self.conn, signal_id):
            return True
        pos = storage.get_position(self.conn, signal_id)
        return storage.is_position_open(pos)

    def _sweep_protective_orphans(self, lang: str, out: dict[str, Any]) -> None:
        from signalpilot.execution.adapter_lock import adapter_order_lock
        from signalpilot.execution.idempotency import infer_leg_from_client_order_id, remember_order
        from signalpilot.execution.near_entry import is_stop_or_tp_leg

        adapter = self.manager.adapter
        fetch_stops = getattr(adapter, "_fetch_open_stop_orders", None)
        if fetch_stops is None:
            return
        try:
            stop_rows = fetch_stops(None)
        except Exception as exc:  # noqa: BLE001
            logger.debug("orphan sweep stopOrders list failed: %s", exc)
            stop_rows = []
        try:
            active_rows = adapter.fetch_open_orders()
        except Exception as exc:  # noqa: BLE001
            logger.warning("orphan sweep open orders failed: %s", exc)
            return

        flat_cache: dict[str, bool] = {}
        seen: set[str] = set()

        def _symbol_is_flat(symbol: str) -> bool:
            if symbol in flat_cache:
                return flat_cache[symbol]
            try:
                remote = adapter.fetch_position(symbol)
                tol = self._lot_tolerance(symbol)
                flat_cache[symbol] = _venue_qty(remote) <= tol
            except Exception as exc:  # noqa: BLE001
                logger.debug("orphan sweep position %s: %s", symbol, exc)
                flat_cache[symbol] = False
            return flat_cache[symbol]

        def _consider(
            *,
            client_order_id: str,
            order_id: str,
            symbol: str | None,
            leg: str,
            raw_reduce: Any,
        ) -> None:
            cid = str(client_order_id or "").strip()
            if not cid.startswith("mtb") or cid in seen:
                return
            if not is_stop_or_tp_leg(leg):
                return
            if raw_reduce is not None and raw_reduce not in (True, "true", "TRUE", 1, "1"):
                return
            sym = str(symbol or "").strip()
            if not sym:
                row_sym = self.conn.execute(
                    "SELECT symbol FROM orders WHERE client_order_id = ? LIMIT 1",
                    (cid,),
                ).fetchone()
                if row_sym is not None and row_sym[0]:
                    sym = str(row_sym[0])
            if not sym:
                return
            sid = self._signal_for_client_order(cid)
            if not sid or self._signal_has_live_exposure(sid):
                return
            if not _symbol_is_flat(sym):
                return
            seen.add(cid)
            try:
                with adapter_order_lock():
                    adapter.cancel_order(
                        order_id,
                        sym,
                        client_order_id=cid,
                        stop=is_stop_or_tp_leg(leg),
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("orphan sweep cancel %s failed: %s", cid, exc)
                return
            remember_order(
                self.conn,
                client_order_id=cid,
                exchange_order_id=order_id or None,
                signal_id=sid,
                leg=leg,
                symbol=sym,
                side=None,
                status="cancelled",
                qty=None,
                filled=None,
                price=None,
            )
            storage.append_risk_audit(
                self.conn,
                action="protective_orphan_cancelled",
                detail=f"signal={sid} cid={cid} symbol={sym}",
            )
            self._trade_alert(
                "protective_orphan_cancelled",
                sid,
                tpl.render_protective_orphan_cancelled(
                    signal_id=sid,
                    symbol=sym,
                    client_order_id=cid,
                    lang=lang,
                ),
                extra=cid,
            )
            out["actions"] += 1
            out["alerts"] += 1

        unify_symbol = None
        try:
            from signalpilot.exchange.kucoin import _unify_kucoin_symbol as unify_symbol
        except ImportError:
            unify_symbol = None

        for raw in stop_rows:
            if not isinstance(raw, dict):
                continue
            cid = str(raw.get("clientOid") or raw.get("clientOrderId") or "")
            oid = str(raw.get("id") or raw.get("orderId") or "")
            sym = (
                unify_symbol(raw.get("symbol"), futures=True)
                if unify_symbol is not None
                else str(raw.get("symbol") or "")
            )
            leg = infer_leg_from_client_order_id(cid)
            _consider(
                client_order_id=cid,
                order_id=oid,
                symbol=sym,
                leg=leg,
                raw_reduce=raw.get("reduceOnly"),
            )

        for row in active_rows:
            if not isinstance(row, dict):
                continue
            st = str(row.get("status") or "").lower()
            if st not in _OPEN_ORDER and st != "open":
                continue
            cid = str(row.get("clientOrderId") or row.get("client_order_id") or "")
            oid = str(row.get("id") or row.get("orderId") or "")
            sym = str(row.get("symbol") or "")
            leg = infer_leg_from_client_order_id(cid)
            ro = row.get("reduceOnly", row.get("reduce_only"))
            _consider(
                client_order_id=cid,
                order_id=oid,
                symbol=sym,
                leg=leg,
                raw_reduce=ro if ro is not None else True,
            )

    def _stale_seconds(self) -> float:
        rc = getattr(self.manager.config, "reconciler", None)
        return float(getattr(rc, "stale_signal_seconds", 600) or 600)

    def _held_signal_ids(self) -> set[str]:
        held: set[str] = set()
        for pos in storage.list_open_positions(self.conn):
            sid = str(pos.get("signal_id") or "")
            if sid:
                held.add(sid)
        for order in storage.list_open_orders(self.conn):
            sid = str(order.get("signal_id") or "")
            if not sid:
                continue
            leg = str(order.get("leg") or "").lower()
            if leg == "entry" or leg.startswith("entry"):
                held.add(sid)
        return held

    def _refresh_stale_held(self, *, seen_ids: set[str]) -> int:
        """One GET per stale held signal per reconciler cycle (never infer closes)."""
        if self.client is None or not hasattr(self.client, "get_signal"):
            return 0
        from signalpilot.signals.poller import SignalPoller

        held = self._held_signal_ids() - set(seen_ids)
        if not held:
            return 0
        stale_s = self._stale_seconds()
        now = datetime.now(UTC)
        lookups = 0
        # Reuse poller processing so site_status / events stay consistent.
        poller = SignalPoller(
            self.client,
            self.conn,
            self.manager.config,
            refresh_truncated=False,
            incremental=False,
            poll_regime=False,
        )
        for signal_id in sorted(held):
            row = storage.get_processed(self.conn, signal_id)
            if row is not None and row.site_updated_at:
                try:
                    last = datetime.fromisoformat(row.site_updated_at)
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=UTC)
                    if (now - last.astimezone(UTC)).total_seconds() < stale_s:
                        continue
                except ValueError:
                    pass
            try:
                fresh = self.client.get_signal(signal_id)
            except Exception as exc:  # noqa: BLE001
                from signalpilot.execution import mtb_lookup as ml

                status_code = getattr(exc, "status_code", None)
                try:
                    code_i = int(status_code) if status_code is not None else None
                except (TypeError, ValueError):
                    code_i = None
                kind = ml.lookup_error_kind(exc)
                alert_checks = int(
                    getattr(self.manager.config.reconciler, "persistent_404_alert_checks", 3)
                    or 3
                )
                pos = storage.get_position(self.conn, signal_id) or {}
                held_sid = signal_id

                def _unreachable_notify(text: str, *, _sid: str = held_sid) -> None:
                    self._trade_alert("signal_unreachable", _sid, text, extra="404")

                ml.record_lookup_failure(
                    self.conn,
                    held_sid,
                    status_code=code_i,
                    held=True,
                    alert_checks=alert_checks,
                    min_span_seconds=15 * 60,
                    notify=_unreachable_notify,
                    lang=str(
                        getattr(
                            getattr(self.manager, "trade_alerts", None),
                            "_lang_code",
                            lambda: "en",
                        )()
                    ),
                    symbol=pos.get("symbol"),
                    side=pos.get("side"),
                    error=str(exc),
                    kind=kind,
                )
                logger.warning("reconciler stale GET failed signal=%s: %s", signal_id, exc)
                continue
            from signalpilot.execution import mtb_lookup as ml

            ml.record_lookup_success(self.conn, signal_id)
            lookups += 1
            for event in poller.process_signal(fresh):
                if event.kind == "SignalClosed":
                    from signalpilot.execution.close_mirror import SiteCloseMirror

                    SiteCloseMirror(self.manager, client=self.client).observe(event.signal)
                elif event.kind == "SignalCancelled" or (
                    event.kind == "SignalUpdated"
                    and event.signal.status in ("cancelled", "expired")
                ):
                    self.manager.handle_site_cancel_or_expire(event.signal)
        return lookups

    def _fetch_open_signals(self) -> tuple[list[NormalizedSignal], bool]:
        try:
            market_type = None
            cfg = getattr(self.manager, "config", None)
            if cfg is not None:
                market_type = str(getattr(getattr(cfg, "exchange", None), "market_type", "") or "") or None
            pages = self.client.iter_signal_pages(only_open=True, market_type=market_type)
        except Exception as exc:  # noqa: BLE001
            self.last_mtb_error = str(exc)[:300]
            logger.warning("reconciler mtb walk failed: %s", exc)
            return [], False
        if not pages:
            return [], True
        last = pages[-1]
        if last.has_more:
            self.last_mtb_error = "pagination_incomplete"
            logger.warning("reconciler mtb walk ended with has_more=true")
            return [], False
        items: list[NormalizedSignal] = []
        for page in pages:
            items.extend(page.items)
        return items, True

    def _venue_signal(self, signal: NormalizedSignal) -> NormalizedSignal:
        from signalpilot.execution.scaled_symbol import venue_signal

        return venue_signal(self.manager, signal)

    def _symbol(self, signal: NormalizedSignal) -> str:
        from signalpilot.execution.manager import signal_to_ccxt_symbol

        return signal_to_ccxt_symbol(signal.symbol) or str(signal.symbol or "")

    def _lot_tolerance(self, symbol: str) -> float:
        limits = self.manager._limits_for(symbol)
        step = getattr(limits, "amount_step", None) if limits is not None else None
        if step is not None and float(step) > 0:
            return float(step)
        return 1e-9

    def _has_sl_order(self, signal_id: str) -> bool:
        for row in storage.list_open_orders(self.conn):
            if str(row.get("signal_id") or "") != signal_id:
                continue
            leg = str(row.get("leg") or "").lower()
            if leg in ("sl", "stop", "stop_loss"):
                st = str(row.get("status") or "").lower()
                if st in _OPEN_ORDER or st == "open":
                    return True
        pos = storage.get_position(self.conn, signal_id)
        return bool(pos and pos.get("has_stop"))

    def _trade_alert(self, kind: str, signal_id: str, text: str, *, extra: str = "") -> None:
        cfg = self.manager.config
        if not cfg.notifications.trade_alerts:
            return
        alerts = getattr(self.manager, "trade_alerts", None)
        if alerts is None:
            return
        try:
            alerts.alert(kind, signal_id, text, extra=extra)
        except Exception as exc:  # noqa: BLE001
            logger.warning("reconciler trade alert failed: %s", exc)