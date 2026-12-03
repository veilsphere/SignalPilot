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
    return str(proc.last_status or "").lower() in ("closed", "cancelled", "expired")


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
                self._trade_alert(
                    "missed_signal",
                    signal.id,
                    tpl.render_missed_signal(
                        signal_id=signal.id,
                        symbol=signal.symbol or "?",
                        reason=near,
                        lang=lang,
                    ),
                    extra=near,
                )
                out["alerts"] += 1
                continue
            if self.reentry_enabled and self.manager.state.value == "running":
                result = self.manager.handle_signal_opened(venue_sig)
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
        return out

    def _fetch_open_signals(self) -> tuple[list[NormalizedSignal], bool]:
        try:
            pages = self.client.iter_signal_pages(only_open=True)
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