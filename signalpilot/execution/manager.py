"""Execution manager: signal → orders → protective legs (paper + live adapters)."""

from __future__ import annotations

import dataclasses
import logging
import math
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from signalpilot.config import AppConfig, ProcessState
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.exchange.markets_cache import MarketsCache
from signalpilot.exchange.precision import snap_amount_for_market, snap_price_for_market
from signalpilot.execution.adapter_lock import adapter_order_lock
from signalpilot.execution.entry_reasons import is_transient_entry_reason
from signalpilot.execution.follow_api import (
    follow_api_enabled,
    is_binding_emergency_reason,
)
from signalpilot.execution.guardian import (
    audit_protection,
    reconcile_fill_vs_protection,
    repair_stop_if_missing,
)
from signalpilot.execution.idempotency import (
    find_existing,
    make_client_order_id,
    next_client_order_id,
    remember_order,
)
from signalpilot.execution.near_entry import (
    FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS,
    is_stop_or_tp_leg,
    limit_rest_entry_allowed,
    near_entry_skip_reason,
    price_is_near_entry,
    signal_age_seconds,
)
from signalpilot.execution.order_status import local_order_status
from signalpilot.execution.scaled_symbol import venue_signal
from signalpilot.execution.states import OrderState, PositionState
from signalpilot.execution.transition import transition_order, transition_position
from signalpilot.execution.unknown_guard import blocks_new_entry
from signalpilot.execution.venue_reject import is_definite_venue_reject
from signalpilot.feedback.mtb import record_event
from signalpilot.regime.consumer import MarketRegimeConsumer
from signalpilot.risk.api_leverage import resolve_execution_leverage
from signalpilot.risk.limits import RiskGuard
from signalpilot.risk.sizing import MarketLimits, PositionSizer, SizingResult
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

OrderSide = Literal["buy", "sell"]


def _tp_portions(n: int, split: str, custom: list[float] | None) -> list[float]:
    if n <= 0:
        return []
    if n == 1:
        return [1.0]
    if split == "custom" and custom:
        if abs(sum(custom) - 1.0) > 1e-9 or len(custom) != n:
            raise ValueError("custom_portions must match TP count and sum to 1.0")
        return list(custom)
    if split == "first_heavy":
        first = 0.5
        rest = (1.0 - first) / (n - 1)
        return [first] + [rest] * (n - 1)
    return [1.0 / n] * n


def signal_to_ccxt_symbol(symbol: str | None) -> str | None:
    if not symbol:
        return None
    s = symbol.strip().upper()
    if "/" in s:
        return s
    # BTCUSDT → BTC/USDT (assume USDT quote when trailing).
    for quote in ("USDT", "USDC", "USD", "BTC", "ETH"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[: -len(quote)]}/{quote}"
    return s


def _tp_leg_index(leg: str) -> int | None:
    leg = leg.lower()
    return int(leg[2:]) if leg.startswith("tp") and leg[2:].isdigit() else None


def _stop_move_allowed(
    *,
    side: str,
    new_sl: float,
    current_sl: float | None,
    initial_sl: float | None,
) -> str | None:
    """Reject SL moves that widen past ``initial_sl`` or loosen vs the working stop.

    Mirror only *tightening* inside the initial envelope:
    long: new > current and new >= initial; short: new < current and new <= initial.
    """
    eps = 1e-12 * max(1.0, abs(new_sl))
    if side == "long":
        if initial_sl is not None and new_sl < float(initial_sl) - eps:
            return "sl_widens_initial"
        if current_sl is not None and new_sl < float(current_sl) - eps:
            return "sl_loosens"
        return None
    if side == "short":
        if initial_sl is not None and new_sl > float(initial_sl) + eps:
            return "sl_widens_initial"
        if current_sl is not None and new_sl > float(current_sl) + eps:
            return "sl_loosens"
        return None
    return "unknown_side"


class ExecutionManager:
    """Turns accepted signals into exchange orders. Starts in stopped state."""

    def __init__(
        self,
        config: AppConfig,
        adapter: Any,
        conn: sqlite3.Connection,
        *,
        risk_guard: RiskGuard | None = None,
    ) -> None:
        self.config = config
        self.adapter = adapter
        self.conn = conn
        self.state: ProcessState = ProcessState.stopped
        from signalpilot.risk.settings import load_risk_settings

        settings_kw: dict[str, object] = {}
        if getattr(config.risk, "hard_max_risk_pct", None) is not None:
            settings_kw["hard_max_risk_pct"] = config.risk.hard_max_risk_pct
        paper_reduce = (
            bool(getattr(config.risk, "reduce_to_fit", False)) and config.mode.value == "paper"
        )
        settings_kw["reduce_to_fit"] = paper_reduce
        try:
            sizer_settings = load_risk_settings(**settings_kw)
        except Exception:
            sizer_settings = load_risk_settings()
        self.sizer = PositionSizer(
            config=config.sizing, leverage=config.leverage, settings=sizer_settings
        )
        self.risk_guard = risk_guard or RiskGuard(
            conn,
            config.risk,
            safety=config.safety,
            exchange_market_type=config.exchange.market_type,
        )
        self._strategy_by_signal: dict[str, str | None] = {}
        self.emergency = EmergencyEngine(conn)
        self.regime = MarketRegimeConsumer(conn)
        self.reconciled = not config.recovery.block_entries_until_reconciled
        self._post_disconnect_hold = False
        self._symbol_by_signal: dict[str, str] = {}
        self.trade_alerts: Any | None = None
        self._entry_fill_alerted: set[str] = set()
        # Persists across reconciler cycles for venue stop repair escalation.
        self._venue_stop_repair_streak: dict[str, int] = {}
        data_dir = getattr(config, "data_dir", None)
        self.markets_cache = (
            MarketsCache.for_data_dir(data_dir)
            if data_dir is not None
            else MarketsCache(Path("data") / "markets-cache.json")
        )
        self._install_exchange_event_hook()

    def _install_exchange_event_hook(self) -> None:
        install = getattr(self.adapter, "set_event_hook", None)
        if not callable(install):
            return
        from signalpilot.execution.order_audit import record_adapter_exchange_event

        venue = str(getattr(self.adapter, "venue", self.config.exchange.name))
        mt = self.config.exchange.market_type

        def _hook(**kwargs: Any) -> None:
            record_adapter_exchange_event(self.conn, venue=venue, market_type=mt, **kwargs)

        install(_hook)

    def _record_order_event(self, **kwargs: Any) -> None:
        from signalpilot.execution.order_audit import record_order_event

        try:
            record_order_event(
                self.conn,
                venue=str(getattr(self.adapter, "venue", self.config.exchange.name)),
                market_type=self.config.exchange.market_type,
                **kwargs,
            )
        except Exception:
            logger.exception("order audit write failed")

    def _maybe_trip_circuit_from_order_failure(
        self,
        outcome: str,
        *,
        definite: bool = False,
        signal_id: str | None = None,
        venue_info: Any | None = None,
        detail: str | None = None,
    ) -> None:
        if outcome not in ("failure", "rejected"):
            return
        from signalpilot.execution.safety.circuit_breaker import (
            maybe_trip_circuit_breaker,
            record_circuit_failure,
            should_count_order_failure,
        )

        if not should_count_order_failure(
            outcome=outcome,
            definite=definite,
            venue_info=venue_info,
            detail=detail,
        ):
            return
        n = record_circuit_failure(
            self.conn,
            safety=self.config.safety,
            kind="order_failure",
            signal_id=signal_id,
        )
        maybe_trip_circuit_breaker(
            self.conn,
            self.config,
            failure_count=n,
            alert=getattr(self, "trade_alerts", None) and self.trade_alerts.alert,
        )

    def mark_reconciled(self) -> None:
        self.reconciled = True
        self._post_disconnect_hold = False
        from signalpilot.operator_audit import append_operator_audit

        append_operator_audit(
            self.conn,
            action="reconcile_complete",
            category="system",
            actor="system",
            source="worker",
            detail="startup reconcile finished; new entries may proceed",
        )

    def mark_unreconciled(self, *, reason: str = "disconnect") -> None:
        """Block new entries after a venue disconnect until reconcile finishes.

        Protective exits, stop replacement, and site closes stay available.
        """
        self.reconciled = False
        self._post_disconnect_hold = True
        storage.append_risk_audit(
            self.conn,
            action="awaiting_reconcile",
            detail=f"reason={reason}",
        )

    def start(self) -> None:
        if self.state == ProcessState.killed or self.risk_guard.state.killed:
            raise RuntimeError("Process is killed; reset kill switch before starting")
        self.state = ProcessState.running
        self.risk_guard.log_config_apply("execution_start")
        try:
            self.refresh_markets_cache()
        except Exception as exc:
            logger.warning("markets cache refresh on start failed: %s", exc)

    def pause(self) -> None:
        self.state = ProcessState.paused

    def stop(self) -> None:
        self.state = ProcessState.stopped

    def plan_entry(
        self,
        signal: NormalizedSignal,
        *,
        equity: float,
        limits: MarketLimits | None = None,
        entry_ref: float | None = None,
        leverage: int | None = None,
    ) -> SizingResult:
        return self.sizer.plan_entry(
            signal,
            equity=equity,
            limits=limits,
            entry_ref=entry_ref,
            follow_api=self._follow_api(),
            max_portfolio_risk_pct=self._binding_portfolio_cap_pct(),
            reduce_to_fit=self._reduce_to_fit_enabled(),
            mode=self.config.mode.value,
            market_type=str(self.config.exchange.market_type),
            leverage=leverage,
        )

    def _binding_portfolio_cap_pct(self) -> float:
        yaml_cap = float(self.config.risk.max_portfolio_risk_pct)
        env_cap = float(self.sizer.settings.max_total_open_risk_pct)
        return min(yaml_cap, env_cap)

    def _reduce_to_fit_enabled(self) -> bool:
        return (
            bool(getattr(self.config.risk, "reduce_to_fit", False))
            and self.config.mode.value == "paper"
        )

    def on_breakeven(self, signal_id: str) -> bool:
        return self.sizer.mark_breakeven(signal_id)

    def on_closed(self, signal_id: str) -> None:
        self.sizer.close(signal_id)
        self._strategy_by_signal.pop(signal_id, None)
        storage.mark_signal_protective_orders_closed(self.conn, signal_id)

    def _estimate_close_pnl(
        self, signal_id: str, pos: dict[str, Any] | None, *, reason: str
    ) -> float:
        """Best-effort realized PnL for daily-loss / streak guards (never blocks the close)."""
        if not pos:
            return 0.0
        try:
            qty = abs(float(pos.get("qty") or 0.0))
            entry = float(pos.get("entry_price") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if qty <= 0 or entry <= 0:
            return 0.0
        side = str(pos.get("side") or "").lower()
        exit_px: float | None = None
        book_pos = self.sizer.book.get(signal_id)
        if reason in {"sl", "stop"} and book_pos is not None and book_pos.initial_qty > 0:
            # Full SL ≈ −initial_risk when size still full.
            return -abs(float(book_pos.initial_risk_usdt)) * (qty / book_pos.initial_qty)
        signal = self._load_signal(signal_id)
        if signal is not None:
            stop = signal.sl if reason in {"sl", "stop"} else signal.close_price
            if stop is None and reason in {"sl", "stop"}:
                stop = signal.initial_sl
            if stop is not None:
                try:
                    exit_px = float(stop)
                except (TypeError, ValueError):
                    exit_px = None
        if exit_px is None:
            return 0.0
        if side in {"long", "buy"}:
            return (exit_px - entry) * qty
        if side in {"short", "sell"}:
            return (entry - exit_px) * qty
        return 0.0

    def _record_close_risk(
        self, signal_id: str, pos: dict[str, Any] | None, *, reason: str
    ) -> None:
        pnl = self._estimate_close_pnl(signal_id, pos, reason=reason)
        try:
            equity = float(self.adapter.fetch_balance_quote("USDT"))
        except Exception:
            equity = float(self.risk_guard.state.equity_high_water or 0.0)
        via_sl = reason in {"sl", "stop"} or str(reason).lower().endswith("_sl")
        self.risk_guard.record_realized_pnl(pnl, equity=equity, via_sl=via_sl)

    def _trade_alert_entry_filled(
        self, signal_id: str, symbol: str, side: str | None, qty: float, price: float
    ) -> None:
        if signal_id in self._entry_fill_alerted:
            return
        alerts = self.trade_alerts
        if alerts is None:
            return
        self._entry_fill_alerted.add(signal_id)
        try:
            alerts.entry_filled(
                signal_id=signal_id,
                symbol=symbol,
                side=str(side or "?"),
                qty=qty,
                price=price,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("trade alert entry_filled failed signal=%s: %s", signal_id, exc)

    def _trade_alert_position_closed(
        self, signal_id: str, symbol: str, pos: dict[str, Any], *, reason: str
    ) -> None:
        alerts = self.trade_alerts
        if alerts is None:
            return
        try:
            alerts.position_closed(
                signal_id=signal_id,
                symbol=symbol,
                side=str(pos.get("side")) if pos.get("side") else None,
                reason=reason,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("trade alert position_closed failed signal=%s: %s", signal_id, exc)

    def _venue_signal(self, signal: NormalizedSignal) -> NormalizedSignal:
        return venue_signal(self, signal)

    def handle_signal_opened(self, signal: NormalizedSignal) -> dict[str, Any]:
        """Size and place entry (+ protective legs after fill). No-op unless running."""
        signal = self._venue_signal(signal)
        sticky = self._sticky_skip_block(signal)
        if sticky is not None:
            return sticky
        result = self._execute_signal_opened(signal)
        self._finalize_entry_attempt(signal, result)
        return result

    def _sticky_skip_block(self, signal: NormalizedSignal) -> dict[str, Any] | None:
        """Refuse automatic retries of sticky skips unless paper reconsideration applies."""
        from signalpilot.execution.entry_reasons import (
            is_risk_or_sizing_skip,
            is_sticky_entry_skip,
        )

        existing = storage.get_processed(self.conn, signal.id)
        if existing is None or not existing.skip_reason:
            return None
        if not is_sticky_entry_skip(existing.skip_reason):
            return None
        if existing.skipped_raw_hash and existing.skipped_raw_hash != signal.raw_hash():
            return None
        if is_risk_or_sizing_skip(existing.skip_reason) and self._risk_reconsider_allowed(signal):
            snap = self._risk_reconsider_snapshot(signal.id)
            self._store_risk_reconsider_snapshot(
                signal.id, attempts=int(snap.get("attempts") or 0) + 1
            )
            return None
        return {"ok": False, "reason": existing.skip_reason, "sticky_skip": True}

    def _risk_reconsider_allowed(self, signal: NormalizedSignal) -> bool:
        from signalpilot.execution.entry_reasons import MAX_RISK_RECONSIDER_ATTEMPTS

        rc = getattr(self.config, "reconciler", None)
        if not bool(getattr(rc, "reconsider_risk_skips", False)):
            return False
        if str(self.config.mode.value) != "paper":
            return False
        if self.state != ProcessState.running:
            return False
        if str(signal.status or "").lower() in ("closed", "cancelled", "expired"):
            return False
        from signalpilot.execution.close_mirror import is_site_closed

        if is_site_closed(self.conn, signal.id):
            return False
        max_attempts = int(
            getattr(rc, "reconsider_risk_skips_max_attempts", MAX_RISK_RECONSIDER_ATTEMPTS)
            or MAX_RISK_RECONSIDER_ATTEMPTS
        )
        snap = self._risk_reconsider_snapshot(signal.id)
        attempts = int(snap.get("attempts") or 0)
        if attempts >= max_attempts:
            return False
        if not self._risk_reconsider_material_change(signal, snap):
            return False
        symbol = signal_to_ccxt_symbol(signal.symbol)
        if not symbol or self._mark_price(symbol) is None:
            return False
        return True

    def _risk_reconsider_key(self, signal_id: str) -> str:
        return f"risk_reconsider:{signal_id}"

    def _risk_reconsider_snapshot(self, signal_id: str) -> dict[str, Any]:
        import json

        raw = storage.get_meta(self.conn, self._risk_reconsider_key(signal_id))
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _store_risk_reconsider_snapshot(
        self, signal_id: str, *, attempts: int | None = None
    ) -> None:
        import json

        prev = self._risk_reconsider_snapshot(signal_id)
        equity = None
        try:
            equity = float(self.adapter.fetch_balance_quote("USDT"))
        except Exception:
            equity = prev.get("equity")
        payload = {
            "attempts": int(prev.get("attempts") or 0) if attempts is None else int(attempts),
            "equity": equity,
            "book_risk": float(self.sizer.book.total_open_risk_usdt()),
            "raw_hash": (storage.get_processed(self.conn, signal_id) or None)
            and storage.get_processed(self.conn, signal_id).raw_hash,
        }
        storage.set_meta(self.conn, self._risk_reconsider_key(signal_id), json.dumps(payload))

    def _risk_reconsider_material_change(
        self, signal: NormalizedSignal, snap: dict[str, Any]
    ) -> bool:
        if not snap:
            return True
        if snap.get("raw_hash") and snap.get("raw_hash") != signal.raw_hash():
            return True
        try:
            equity = float(self.adapter.fetch_balance_quote("USDT"))
        except Exception:
            return False
        prev_eq = snap.get("equity")
        if prev_eq is None:
            return True
        if abs(float(equity) - float(prev_eq)) > max(1e-6, 0.005 * abs(float(prev_eq))):
            return True
        prev_risk = snap.get("book_risk")
        if prev_risk is None:
            return True
        return abs(float(self.sizer.book.total_open_risk_usdt()) - float(prev_risk)) > 1e-9

    def _finalize_entry_attempt(self, signal: NormalizedSignal, result: dict[str, Any]) -> None:
        """Settle the durable queue and remember a permanent reject.

        Transient blocks (process state, reconcile, emergency, exchange errors)
        stay pending so a later poll can retry and keep the real reason instead
        of looking like too_old. Successful retries clear a previous skip.
        """
        from signalpilot.execution import entry_retry

        ok = bool(result.get("ok"))
        if ok:
            entry_retry.clear(self.conn, signal.id)
            storage.complete_queue_for_signal(self.conn, signal.id, status="done")
            from signalpilot.operator_audit import append_operator_audit

            if result.get("reason") != "already_open":
                append_operator_audit(
                    self.conn,
                    action="signal_entered",
                    category="trading",
                    actor="worker",
                    source="worker",
                    detail=f"{signal.id} {signal.symbol or ''}".strip(),
                )
            existing = storage.get_processed(self.conn, signal.id)
            if existing is not None and existing.raw_hash and existing.skip_reason:
                storage.upsert_processed(
                    self.conn,
                    signal_id=signal.id,
                    status=existing.last_status,
                    raw_hash=existing.raw_hash,
                    clear_skip=True,
                )
            return
        reason = result.get("reason")
        reason_text = str(reason) if reason else ""
        if not ok and reason_text:
            self._alert_entry_skipped(signal, reason_text)
        prev = storage.get_processed(self.conn, signal.id)
        repeated = bool(prev and prev.skip_reason == reason_text and reason_text)
        # Price / funds blocks: pace the next re-check (no per-poll venue calls).
        entry_retry.record_block(self.conn, signal.id, reason_text)
        # Place/cancel/close failures are recorded at the adapter call site.
        # Other blocks (near-entry, risk, sizing, process state) are skips here;
        # the same reason again on a re-check is not logged again.
        if reason_text and not reason_text.startswith("create_order:") and not repeated:
            self._record_order_event(
                intent="skip",
                outcome="skipped",
                signal_id=signal.id,
                symbol=signal_to_ccxt_symbol(signal.symbol) or signal.symbol,
                side="buy" if signal.side == "long" else "sell",
                leg="entry",
                detail=reason_text,
            )
        if is_transient_entry_reason(reason_text or None):
            if reason_text:
                existing = storage.get_processed(self.conn, signal.id)
                raw_hash = (
                    existing.raw_hash
                    if existing is not None and existing.raw_hash
                    else signal.raw_hash()
                )
                storage.upsert_processed(
                    self.conn,
                    signal_id=signal.id,
                    status=(existing.last_status if existing is not None else signal.status),
                    raw_hash=raw_hash,
                    skip_reason=reason_text,
                    symbol=signal.symbol,
                    side=signal.side,
                )
            return
        storage.complete_queue_for_signal(self.conn, signal.id, status="rejected")
        if not reason_text:
            return
        existing = storage.get_processed(self.conn, signal.id)
        raw_hash = (
            existing.raw_hash if existing is not None and existing.raw_hash else signal.raw_hash()
        )
        storage.upsert_processed(
            self.conn,
            signal_id=signal.id,
            status=(existing.last_status if existing is not None else signal.status)
            or signal.status,
            raw_hash=raw_hash,
            skip_reason=reason_text,
            symbol=signal.symbol,
            side=signal.side,
        )
        from signalpilot.execution.entry_reasons import is_risk_or_sizing_skip

        if is_risk_or_sizing_skip(reason_text):
            snap = self._risk_reconsider_snapshot(signal.id)
            self._store_risk_reconsider_snapshot(signal.id, attempts=int(snap.get("attempts") or 0))

    def _alert_entry_skipped(self, signal: NormalizedSignal, reason_text: str) -> None:
        if not self.config.notifications.trade_alerts:
            return
        alerts = self.trade_alerts
        if alerts is None:
            return
        from signalpilot.notify import templates as tpl

        sym = signal.symbol or "?"
        side = signal.side or "?"
        extra = reason_text
        code = None
        if reason_text.startswith("create_order:"):
            from signalpilot.exchange.venue_error import parse_from_exception

            info = parse_from_exception(reason_text.split(":", 1)[-1])
            code = info.official_code or reason_text[:80]
            extra = f"create_order:{code}"
        from signalpilot.notify.telegram_lang import alert_lang_for_config

        lang = alert_lang_for_config(self.config)
        if code is None and reason_text.replace("_", "").isalnum():
            code = reason_text
        if tpl.is_local_risk_skip(code or reason_text):
            snaps = []
            try:
                snaps = storage.list_decision_snapshots(self.conn, signal_id=signal.id, limit=1)
            except Exception:  # noqa: BLE001
                snaps = []
            snap = (
                dict(snaps[0])
                if snaps
                else {
                    "signal_id": signal.id,
                    "symbol": sym,
                    "side": side,
                    "mode": self.config.mode.value,
                    "reason": reason_text,
                    "created_at": "",
                    "correlation_id": "",
                }
            )
            text = tpl.render_risk_rejection(snap, audience="private", lang="fa")
        else:
            text = tpl.render_entry_skipped(
                signal_id=signal.id,
                symbol=sym,
                side=side,
                reason=reason_text,
                reason_code=code,
                lang=lang,
            )
        try:
            alerts.alert("entry_skipped", signal.id, text, extra=extra)
        except Exception as exc:  # noqa: BLE001
            logger.warning("entry_skipped alert failed signal=%s: %s", signal.id, exc)

    def _follow_api(self) -> bool:
        return follow_api_enabled(self.config)

    def _reload_entry_gates(self) -> None:
        """Re-read halt / kill from sqlite so a dashboard or Telegram stop-all
        takes effect on the next entry without restarting the worker."""
        from signalpilot.emergency.engine import EmergencyLevel
        from signalpilot.risk.limits import KillReason

        persisted = storage.load_emergency(self.conn)
        self.emergency.level = EmergencyLevel(int(persisted.level or 0))
        self.emergency.reason = persisted.reason
        self.emergency.detail = persisted.detail
        risk = storage.load_risk_state(self.conn)
        self.risk_guard.state.killed = bool(risk.killed)
        if risk.reason:
            try:
                self.risk_guard.state.reason = KillReason(risk.reason)
            except ValueError:
                self.risk_guard.state.reason = KillReason.manual if risk.killed else None
        elif not risk.killed:
            self.risk_guard.state.reason = None

    def _execute_signal_opened(self, signal: NormalizedSignal) -> dict[str, Any]:
        if self.state != ProcessState.running:
            return {"ok": False, "reason": f"process_{self.state.value}"}
        self._reload_entry_gates()
        from signalpilot.execution.safety.circuit_breaker import (
            circuit_breaker_blocks_entries,
            maybe_auto_reset_circuit_breaker,
        )

        maybe_auto_reset_circuit_breaker(
            self.conn,
            self.config,
            alert=getattr(self, "trade_alerts", None) and self.trade_alerts.alert,
        )
        if circuit_breaker_blocks_entries(self.conn, self.config):
            return {"ok": False, "reason": "circuit_breaker_tripped"}
        if self.config.mode.value != "paper" and self.state != ProcessState.running:
            return {"ok": False, "reason": "not_running"}
        follow = self._follow_api()
        limit_at_signal = follow and str(self.config.entry.type).lower() == "limit"
        if (not self.reconciled) and (
            (not follow) or bool(getattr(self, "_post_disconnect_hold", False))
        ):
            return {"ok": False, "reason": "awaiting_reconcile"}
        if getattr(self.config.risk, "requires_review", False):
            return {"ok": False, "reason": "requires_review"}
        if self.sizer.book.block_new_entries:
            return {"ok": False, "reason": self.sizer.book.block_reason or "unprotected_exposure"}
        if not self.emergency.allows_new_entries():
            if not follow or is_binding_emergency_reason(self.emergency.reason):
                return {"ok": False, "reason": "emergency_block"}
        if not follow and not self.regime.allows_new_entries():
            return {"ok": False, "reason": "regime_block"}

        # The site already closed this signal (explicitly): never enter it.
        if signal.status in ("closed", "cancelled", "expired"):
            return {"ok": False, "reason": "site_closed"}
        from signalpilot.execution.close_mirror import is_site_closed

        if is_site_closed(self.conn, signal.id):
            return {"ok": False, "reason": "site_closed"}

        blocked, unk_reason = blocks_new_entry(
            self.conn, signal_id=signal.id, freeze_others=not follow
        )
        if blocked:
            return {"ok": False, "reason": unk_reason}

        symbol = signal_to_ccxt_symbol(signal.symbol)
        if not symbol:
            return {"ok": False, "reason": "no_symbol"}
        if hasattr(self.adapter, "load_markets"):
            markets = self.adapter.load_markets()
            if symbol not in markets:
                scaled_skip = getattr(self.adapter, "scaled_contract_skip_reason", None)
                if callable(scaled_skip):
                    scaled_reason = scaled_skip(symbol)
                    if scaled_reason:
                        return {"ok": False, "reason": scaled_reason}
        if signal.side not in ("long", "short"):
            return {"ok": False, "reason": "unknown_side"}

        # Spot vs futures books: when the API stamps market_type, refuse a mismatch.
        sig_mt = (signal.market_type or "").strip().lower()
        ex_mt = str(self.config.exchange.market_type or "").strip().lower()
        if sig_mt in ("spot", "usdt_swap") and ex_mt in ("spot", "usdt_swap") and sig_mt != ex_mt:
            return {"ok": False, "reason": "market_type_mismatch"}

        storage.ensure_signal_payload(self.conn, signal)

        # A second handle for a trade already in the book or symbol map is
        # idempotent success, not a new entry against per-symbol/risk caps.
        if (
            signal.id in self._symbol_by_signal
            or signal.id in self.sizer.book
            or signal.id in self._occupied_signal_ids()
        ):
            if signal.id in self._symbol_by_signal or signal.id in self.sizer.book:
                return {"ok": True, "reason": "already_open"}
            # Unfilled entry already reserved for this signal: do not open a second one.
            return {"ok": True, "reason": "already_open"}

        near_reason = self._near_entry_block_reason(
            signal, symbol, follow=follow, limit_at_signal=limit_at_signal
        )
        if near_reason:
            return {"ok": False, "reason": near_reason}

        occupied_ids, symbol_counts = self._entry_occupancy()
        equity_pre = float(self.adapter.fetch_balance_quote("USDT"))
        self.risk_guard.observe_equity(equity_pre)
        if limit_at_signal:
            entry_ref_pre = self._entry_ref(signal) or self._live_entry_ref(signal, symbol)
        else:
            entry_ref_pre = self._live_entry_ref(signal, symbol) or self._entry_ref(signal)
        ok, reason = self.risk_guard.can_open_new(
            open_positions=len(occupied_ids),
            book=self.sizer.book,
            equity=equity_pre,
            signal=signal,
            strategy_by_signal=self._strategy_by_signal,
            symbol_by_signal=self._symbol_by_signal,
            entry_ref=entry_ref_pre,
        )
        if not ok:
            logger.warning("entry blocked signal=%s reason=%s", signal.id, reason)
            record_event(self.conn, "RISK_REJECTED", {"signal_id": signal.id, "reason": reason})
            return {"ok": False, "reason": reason}

        # Symbol concurrency, including unfilled entry orders.
        same = symbol_counts.get(symbol, 0)
        if same >= self.config.risk.max_positions_per_symbol:
            return {"ok": False, "reason": "max_positions_per_symbol"}

        equity = equity_pre

        # Resolve API/config leverage BEFORE sizing, liquidation, and margin checks so
        # margin_usdt, margin>equity, free-margin fit, and pre-trade checks all use the
        # true execution leverage without mutating shared sizer state across signals.
        try:
            exec_lev, lev_src = resolve_execution_leverage(
                signal,
                config_leverage=int(self.config.leverage),
                follow_api=self._follow_api(),
                exchange_market_type=str(self.config.exchange.market_type),
            )
        except Exception as exc:
            return {"ok": False, "reason": f"leverage:{exc}"}
        logger.info(
            "leverage resolved signal=%s lev=%s source=%s follow_api=%s mode=%s",
            signal.id,
            exec_lev,
            lev_src,
            self._follow_api(),
            getattr(signal, "leverage_mode", None),
        )

        limits = self._limits_for(symbol)
        entry_ref = entry_ref_pre
        sizing = self.plan_entry(
            signal,
            equity=equity,
            limits=limits,
            entry_ref=entry_ref,
            leverage=int(exec_lev),
        )
        if not sizing.ok or sizing.quantity is None:
            # Already reserved in the book from a prior successful entry.
            # Do not record a skip or reject the queue for a trade that is open.
            if sizing.reject_reason == "already_open":
                return {"ok": True, "reason": "already_open", "sizing": sizing}
            record_event(
                self.conn,
                "RISK_REJECTED",
                {"signal_id": signal.id, "reason": sizing.reject_reason or "sizing_reject"},
            )
            self._persist_decision_snapshot(
                signal,
                sizing=sizing,
                equity=equity,
                outcome="rejected",
                reason=sizing.reject_reason or "sizing_reject",
                rejection_stage="sizing",
            )
            return {
                "ok": False,
                "reason": sizing.reject_reason or "sizing_reject",
                "sizing": sizing,
            }

        # plan_entry already reserved this signal in the book. Re-adding
        # new_risk_usdt would double-count and can reject a legal first entry
        # (e.g. 1.5% + 1.5% vs a 2.5% portfolio cap).
        ok, reason = self.risk_guard.can_open_new(
            open_positions=self.sizer.book.open_count(),
            book=self.sizer.book,
            new_risk_usdt=float(sizing.risk_usdt or 0.0),
            equity=equity,
            already_reserved=True,
        )
        if not ok:
            self.sizer.close(signal.id)
            logger.warning("entry blocked signal=%s reason=%s", signal.id, reason)
            record_event(self.conn, "RISK_REJECTED", {"signal_id": signal.id, "reason": reason})
            return {"ok": False, "reason": reason}

        live_like = self.config.mode.value not in {"paper", "shadow", "backtest"}
        info = self._market_info(symbol, required=live_like)
        if live_like and (
            info is None
            or not (getattr(info, "amount_increment", None) or getattr(info, "amount_step", None))
        ):
            self.sizer.close(signal.id)
            return {"ok": False, "reason": "missing_market_increment"}
        if info is not None:
            snapped = snap_amount_for_market(float(sizing.quantity), info)
            if not snapped.ok or snapped.amount is None:
                self.sizer.close(signal.id)
                return {
                    "ok": False,
                    "reason": snapped.reject_reason or "below_min_amount",
                    "sizing": sizing,
                }
            orig_qty = float(sizing.quantity)
            snapped_qty = float(snapped.amount)
            if orig_qty > 0 and abs(snapped_qty - orig_qty) > 1e-12:
                ratio = snapped_qty / orig_qty
                new_notional = (
                    sizing.notional_usdt * ratio
                    if sizing.notional_usdt is not None
                    else (snapped_qty * sizing.entry if sizing.entry is not None else None)
                )
                new_margin = (
                    sizing.margin_usdt * ratio
                    if sizing.margin_usdt is not None
                    else (
                        new_notional / max(1, int(exec_lev)) if new_notional is not None else None
                    )
                )
                new_risk = sizing.risk_usdt * ratio if sizing.risk_usdt is not None else None
                sizing = SizingResult(
                    **{
                        **sizing.__dict__,
                        "quantity": snapped_qty,
                        "notional_usdt": new_notional,
                        "margin_usdt": new_margin,
                        "risk_usdt": new_risk,
                    }
                )
                book_pos = self.sizer.book.get(signal.id)
                if book_pos is not None and new_risk is not None:
                    book_pos.initial_qty = snapped_qty
                    book_pos.remaining_qty = snapped_qty
                    book_pos.initial_risk_usdt = new_risk
            else:
                sizing = SizingResult(**{**sizing.__dict__, "quantity": snapped_qty})

        from signalpilot.risk.liquidation import entry_blocked_by_liquidation

        api_min_liq = getattr(signal, "min_liq_distance_pct", None)
        if api_min_liq is None and isinstance(getattr(signal, "futures_sizing", None), dict):
            api_min_liq = signal.futures_sizing.get("min_liq_distance_pct")

        if entry_blocked_by_liquidation(
            market_type=self.config.exchange.market_type,
            margin_mode=self.config.margin_mode,
            side=signal.side,
            entry=sizing.entry,
            stop=sizing.stop,
            leverage=int(exec_lev),
            fee_pct_per_side=self.sizer.settings.fee_pct_per_side,
            market_info=info,
            min_liq_distance_pct=api_min_liq if self._follow_api() else None,
        ):
            self.sizer.close(signal.id)
            logger.warning("entry blocked signal=%s reason=stop_beyond_liquidation", signal.id)
            record_event(
                self.conn,
                "RISK_REJECTED",
                {"signal_id": signal.id, "reason": "stop_beyond_liquidation"},
            )
            return {"ok": False, "reason": "stop_beyond_liquidation", "sizing": sizing}

        margin_block, sizing = self._apply_free_margin_fit(
            sizing, limits=limits, signal_id=signal.id
        )
        if margin_block:
            self.sizer.close(signal.id)
            logger.warning("entry blocked signal=%s reason=%s", signal.id, margin_block)
            record_event(
                self.conn, "RISK_REJECTED", {"signal_id": signal.id, "reason": margin_block}
            )
            return {"ok": False, "reason": margin_block, "sizing": sizing}

        from signalpilot.execution.safety.pre_trade import check_pre_trade

        pre_skip = check_pre_trade(
            signal,
            sizing=sizing,
            config=self.config,
            adapter=self.adapter,
            conn=self.conn,
            symbol=symbol,
            equity=equity,
        )
        if pre_skip:
            self.sizer.close(signal.id)
            self._alert_entry_skipped(signal, pre_skip)
            record_event(self.conn, "RISK_REJECTED", {"signal_id": signal.id, "reason": pre_skip})
            return {"ok": False, "reason": pre_skip, "sizing": sizing}

        side: OrderSide = "buy" if signal.side == "long" else "sell"
        client_id = make_client_order_id(signal.id, "entry", 0)
        existing = find_existing(self.conn, client_id)
        if existing:
            st = str(existing.get("status") or "").lower()
            if st == OrderState.unknown.value.lower():
                return {"ok": False, "reason": "unknown_order_block"}
        if existing and existing.get("exchange_order_id"):
            logger.info("Idempotent skip; entry already mapped clientOrderId=%s", client_id)
            return {
                "ok": True,
                "reason": "already_placed",
                "order_id": existing["exchange_order_id"],
            }

        # Prefer adapter-level idempotency (paper / ccxt reconcile).
        order_type = self.config.entry.type
        if limit_at_signal:
            price = self._entry_ref(signal)
        elif order_type == "limit":
            price = entry_ref
        else:
            price = None
        if price is not None and info is not None:
            if live_like and not (
                getattr(info, "price_increment", None) or getattr(info, "price_step", None)
            ):
                self.sizer.close(signal.id)
                return {"ok": False, "reason": "missing_market_increment"}
            px = snap_price_for_market(float(price), info, side=signal.side, kind="limit_entry")
            if not px.ok or px.price is None:
                self.sizer.close(signal.id)
                return {"ok": False, "reason": px.reject_reason or "invalid_price"}
            price = px.price
        params = {"signal_price": entry_ref} if entry_ref is not None else {}

        try:
            if exec_lev != 1 or self.config.exchange.market_type == "usdt_swap":
                self.adapter.set_leverage_and_margin(symbol, exec_lev, self.config.margin_mode)
        except Exception as exc:
            self.sizer.close(signal.id)
            return {"ok": False, "reason": f"leverage:{exc}"}

        storage.append_state_transition(
            self.conn,
            entity_type="order",
            entity_id=client_id,
            from_state=None,
            to_state=OrderState.submitting.value,
            detail=signal.id,
        )
        try:
            with adapter_order_lock():
                order = self.adapter.create_order(
                    symbol,
                    side,
                    order_type,
                    sizing.quantity,
                    price,
                    client_order_id=client_id,
                    params=params,
                )
        except Exception as exc:
            # Reconcile path for uncertain create (skip GET when venue clearly rejected).
            found = None
            definite = is_definite_venue_reject(exc)
            if self.adapter.supports_client_order_id() and not definite:
                found = self.adapter.fetch_order("", symbol, client_order_id=client_id)
            if found is None:
                final_state = OrderState.rejected if definite else OrderState.unknown
                transition_order(
                    self.conn,
                    client_order_id=client_id,
                    from_state=OrderState.submitting.value,
                    to_state=final_state,
                    detail=str(exc),
                )
                remember_order(
                    self.conn,
                    client_order_id=client_id,
                    exchange_order_id=None,
                    signal_id=signal.id,
                    leg="entry",
                    symbol=symbol,
                    side=side,
                    status=final_state.value.lower(),
                    qty=sizing.quantity,
                    filled=0.0,
                    price=entry_ref,
                    qty_decimal=str(Decimal(str(sizing.quantity))),
                    price_decimal=str(Decimal(str(entry_ref))) if entry_ref else None,
                )
                if definite:
                    self.sizer.close(signal.id)
                else:
                    # Timeout / unknown submission: keep the reservation until reconcile.
                    self.sizer.book.mark_in_flight(signal.id)
                from signalpilot.exchange.venue_error import parse_from_exception

                info = parse_from_exception(exc)
                outcome = "rejected" if definite else "failure"
                self._record_order_event(
                    intent="place",
                    outcome=outcome,
                    signal_id=signal.id,
                    symbol=symbol,
                    side=side,
                    leg="entry",
                    client_order_id=client_id,
                    qty=sizing.quantity,
                    price=entry_ref,
                    venue_code=info.official_code,
                    venue_message=info.message,
                    request_id=info.request_id,
                    http_status=info.http_status,
                    detail=info.safe_text,
                )
                self._maybe_trip_circuit_from_order_failure(
                    outcome,
                    definite=definite,
                    signal_id=signal.id,
                    venue_info=info,
                    detail=info.safe_text,
                )
                reason = "definite_venue_reject" if definite else f"create_order:{exc}"
                return {"ok": False, "reason": reason}
            order = found

        remember_order(
            self.conn,
            client_order_id=client_id,
            exchange_order_id=str(order.get("id")) if order.get("id") else None,
            signal_id=signal.id,
            leg="entry",
            symbol=symbol,
            side=side,
            status=str(order.get("status")),
            qty=sizing.quantity,
            filled=float(order.get("filled") or 0.0),
            price=order.get("average") or order.get("price") or entry_ref,
            qty_decimal=str(Decimal(str(sizing.quantity))),
            price_decimal=str(Decimal(str(entry_ref))) if entry_ref is not None else None,
        )
        record_event(
            self.conn, "ORDER_SUBMITTED", {"signal_id": signal.id, "client_order_id": client_id}
        )
        self._record_order_event(
            intent="place",
            outcome="success",
            signal_id=signal.id,
            symbol=symbol,
            side=side,
            leg="entry",
            client_order_id=client_id,
            exchange_order_id=str(order.get("id")) if order.get("id") else None,
            qty=sizing.quantity,
            price=entry_ref,
        )

        filled = float(order.get("filled") or 0.0)
        status = str(order.get("status") or "")
        if status == "rejected":
            self.sizer.close(signal.id)
            return {"ok": False, "reason": order.get("reject_reason") or "rejected", "order": order}

        self._symbol_by_signal[signal.id] = symbol
        self._strategy_by_signal[signal.id] = signal.strategy_id
        self.risk_guard.record_entry_accepted()
        self._persist_decision_snapshot(
            signal,
            sizing=sizing,
            equity=equity,
            outcome="accepted",
            reason=None,
            rejection_stage=None,
        )
        result: dict[str, Any] = {"ok": True, "order": order, "sizing": sizing}

        if filled > 0 or status == "closed":
            fill_qty = filled if filled > 0 else sizing.quantity
            avg = float(order.get("average") or order.get("price") or entry_ref or 0)
            protect = self._place_protective(signal, symbol, fill_qty, avg)
            result["protective"] = protect
            storage.upsert_position(
                self.conn,
                signal_id=signal.id,
                symbol=symbol,
                side=signal.side,
                qty=fill_qty,
                entry_price=avg,
                status="open",
                has_stop=bool(protect.get("stop_ok")),
            )
            self._trade_alert_entry_filled(signal.id, symbol, signal.side, fill_qty, avg)
            try:
                storage.mark_signal_filled(self.conn, signal.id)
                record_event(
                    self.conn,
                    "ORDER_FILLED",
                    {
                        "signal_id": signal.id,
                        "event_type": "ORDER_FILLED",
                        "filled": fill_qty,
                        "filled_at": datetime.now(UTC).isoformat(),
                        "fill_price": avg,
                    },
                    execution_mode=self.config.mode.value,
                )
            except Exception as exc:  # noqa: BLE001 - never block the stop for feedback
                logger.warning("ORDER_FILLED feedback failed signal=%s: %s", signal.id, exc)
            if protect.get("stop_ok"):
                record_event(self.conn, "PROTECTION_CONFIRMED", {"signal_id": signal.id})
                sl_raw = signal.initial_sl if signal.initial_sl is not None else signal.sl
                stop_px = float(sl_raw) if sl_raw is not None else 0.0
                from signalpilot.execution.safety.venue_truth import post_fill_stop_verification

                post_fill_stop_verification(
                    self.conn,
                    self,
                    signal_id=signal.id,
                    symbol=symbol,
                    side=str(signal.side),
                    qty=fill_qty,
                    stop_price=stop_px,
                )
            else:
                fired = self.emergency.trigger(
                    EmergencyLevel.level_1,
                    reason="unprotected_position",
                    detail=signal.id,
                    trigger_key=f"unprotected:{signal.id}",
                )
                if fired and self.config.emergency.auto_apply_l2:
                    self.emergency.apply_actions(
                        self.adapter,
                        l3_reduce_pct=self.config.emergency.l3_reduce_pct,
                        market_type=self.config.exchange.market_type,
                        auto_apply_l3=self.config.emergency.auto_apply_l3,
                    )
            audit_protection(self.conn, emergency=self.emergency, adapter=self.adapter)
            transition_order(
                self.conn,
                client_order_id=client_id,
                from_state=OrderState.submitting.value,
                to_state=OrderState.filled if status == "closed" else OrderState.acknowledged,
            )
        return result

    def _reduce_risk_book(
        self, signal_id: str, *, closed_qty: float, position_qty_before: float
    ) -> None:
        """Shrink tracked risk by the fraction of the *current* position that closed.

        The book holds the planned entry size; the position may differ (partial
        fills, earlier TPs), so apply the same fraction instead of raw units.
        """
        book_pos = self.sizer.book.get(signal_id)
        if book_pos is None or position_qty_before <= 0 or closed_qty <= 0:
            return
        fraction = min(1.0, closed_qty / position_qty_before)
        if fraction >= 1.0 - 1e-9:
            self.sizer.close(signal_id)
            return
        self.sizer.book.reduce(signal_id, book_pos.remaining_qty * fraction)

    def _min_lot_qty(self, symbol: str) -> float:
        from signalpilot.execution.protective_plan import floor_to_lot

        info = self._market_info(symbol)
        if info is None:
            return 1e-9
        min_amt = float(getattr(info, "min_amount", 0.0) or 0.0)
        step = float(getattr(info, "amount_step", 0.0) or getattr(info, "lot_size", 0.0) or 0.0)
        base = min_amt if min_amt > 0 else step
        if base <= 0:
            return 1e-9
        return max(base, floor_to_lot(base, info))

    def _effective_remaining_qty(
        self, signal_id: str, symbol: str, *, db_qty: float | None = None
    ) -> float:
        pos = storage.get_position(self.conn, signal_id)
        local = db_qty if db_qty is not None else float((pos or {}).get("qty") or 0.0)
        venue_qty = local
        try:
            remote = self.adapter.fetch_position(symbol)
            if remote is not None:
                venue_qty = abs(float(remote.get("contracts") or remote.get("size") or 0.0))
        except Exception:
            pass
        if local <= 1e-12 or venue_qty <= 1e-12:
            return 0.0
        return min(local, venue_qty)

    def _close_signal_flat(self, signal_id: str, symbol: str, *, reason: str) -> None:
        pos = storage.get_position(self.conn, signal_id)
        self._cancel_signal_orders(signal_id, legs="protective")
        if pos:
            storage.upsert_position(
                self.conn,
                signal_id=signal_id,
                symbol=symbol,
                side=pos.get("side"),
                qty=0.0,
                entry_price=pos.get("entry_price"),
                status="closed",
                has_stop=False,
            )
        self._record_close_risk(signal_id, pos, reason=reason)
        self.on_closed(signal_id)
        self._symbol_by_signal.pop(signal_id, None)
        storage.mark_signal_locally_closed(self.conn, signal_id)
        storage.append_risk_audit(
            self.conn, action="venue_flat", detail=f"signal={signal_id} via={reason}"
        )
        if pos:
            self._trade_alert_position_closed(signal_id, symbol, pos, reason=reason)

    def handle_tp_fill(
        self,
        signal: NormalizedSignal,
        tp_index: int,
        *,
        filled_qty: float | None = None,
        position_qty_before: float | None = None,
    ) -> dict[str, Any]:
        """After TP N fills: shrink tracked risk, optionally move SL to breakeven."""
        signal = self._venue_signal(signal)
        if filled_qty and position_qty_before:
            self._reduce_risk_book(
                signal.id, closed_qty=filled_qty, position_qty_before=position_qty_before
            )
        n = self.config.sl.move_to_breakeven_after_tp
        if n > 0 and tp_index + 1 >= n:
            sym = self._symbol_by_signal.get(signal.id) or signal_to_ccxt_symbol(signal.symbol)
            if sym:
                rem = self._effective_remaining_qty(signal.id, sym)
                if rem < self._min_lot_qty(sym) - 1e-9:
                    self._close_signal_flat(signal.id, sym, reason=f"tp{tp_index}")
                    return {"ok": True, "breakeven": False, "closed": True}
            self.on_breakeven(signal.id)
            return {"ok": True, "breakeven": True}
        return {"ok": True, "breakeven": False}

    def handle_reduce(
        self,
        signal: NormalizedSignal,
        *,
        reduce_pct: float = 50.0,
    ) -> dict[str, Any]:
        """Partial close (REDUCE vNext); does not cancel protective legs first."""
        signal = self._venue_signal(signal)
        if self.state != ProcessState.running:
            return {"ok": False, "reason": f"process_{self.state.value}"}
        symbol = self._symbol_by_signal.get(signal.id) or signal_to_ccxt_symbol(signal.symbol)
        if not symbol:
            return {"ok": False, "reason": "no_local_symbol"}
        pos = storage.get_position(self.conn, signal.id)
        if not pos:
            return {"ok": False, "reason": "no_position"}
        qty = float(pos["qty"] or 0.0)
        if qty <= 0:
            return {"ok": False, "reason": "zero_qty"}
        reduce_qty = qty * max(0.0, min(100.0, reduce_pct)) / 100.0
        if reduce_pct < 100.0:
            # The venue floors sizes to whole lots: track what will really be closed.
            from signalpilot.execution.protective_plan import floor_to_lot

            rinfo = self._market_info(symbol)
            if rinfo is not None:
                floored = floor_to_lot(reduce_qty, rinfo)
                min_amt = float(getattr(rinfo, "min_amount", 0.0) or 0.0)
                if floored <= 0 or (min_amt > 0 and floored < min_amt):
                    return {"ok": False, "reason": "reduce_below_min_lot"}
                reduce_qty = floored
        side = pos.get("side") or signal.side
        if side not in ("long", "short"):
            return {"ok": False, "reason": "unknown_side"}
        close_side: OrderSide = "sell" if side == "long" else "buy"
        cid = make_client_order_id(signal.id, "reduce", 0)
        with adapter_order_lock():
            try:
                self.adapter.create_order(
                    symbol,
                    close_side,
                    "market",
                    reduce_qty,
                    client_order_id=cid,
                    reduce_only=self.config.exchange.market_type == "usdt_swap",
                )
            except Exception as exc:
                from signalpilot.exchange.venue_error import parse_from_exception

                info = parse_from_exception(exc)
                self._record_order_event(
                    intent="close",
                    outcome="failure",
                    signal_id=signal.id,
                    symbol=symbol,
                    side=close_side,
                    leg="reduce",
                    client_order_id=cid,
                    qty=reduce_qty,
                    venue_code=info.official_code,
                    venue_message=info.message,
                    request_id=info.request_id,
                    http_status=info.http_status,
                    detail=info.safe_text,
                )
                return {"ok": False, "reason": str(exc)}
            self._record_order_event(
                intent="close",
                outcome="success",
                signal_id=signal.id,
                symbol=symbol,
                side=close_side,
                leg="reduce",
                client_order_id=cid,
                qty=reduce_qty,
            )
        new_qty = max(0.0, qty - reduce_qty)
        self._reduce_risk_book(signal.id, closed_qty=reduce_qty, position_qty_before=qty)
        if new_qty <= 0:
            # Flat now: remove the reduce-only SL/TP legs on the venue too.
            self._cancel_signal_orders(signal.id, legs="protective")
        storage.upsert_position(
            self.conn,
            signal_id=signal.id,
            symbol=symbol,
            side=side if isinstance(side, str) else None,
            qty=new_qty,
            entry_price=pos.get("entry_price"),
            status="open" if new_qty > 0 else "closed",
            has_stop=bool(pos.get("has_stop")),
        )
        reconcile_fill_vs_protection(self.conn, signal_id=signal.id, position_qty=new_qty)
        transition_position(
            self.conn,
            signal_id=signal.id,
            from_state=pos.get("status"),
            to_state=PositionState.partially_closed if new_qty > 0 else PositionState.closed,
            detail=f"reduce_{reduce_pct}",
        )
        if new_qty <= 0:
            self.on_closed(signal.id)
        else:
            try:
                self._resize_protection(signal.id, symbol, str(side), new_qty)
            except Exception:  # noqa: BLE001 - the reduce itself already succeeded
                logger.exception("protection resize after reduce failed signal=%s", signal.id)
        return {"ok": True, "reduced_qty": reduce_qty, "remaining_qty": new_qty}

    def _resize_protection(
        self, signal_id: str, symbol: str, side: str, new_qty: float
    ) -> dict[str, Any]:
        """After a partial close, shrink the venue SL / TP ladder to the remaining size.

        New orders are placed FIRST; the old ones are cancelled only once every new
        order is in. If any new TP fails, the new ones are rolled back and the old
        (reduce-only, hence harmless) ones stay.
        """
        from signalpilot.execution.protective_plan import plan_tp_resize, stop_cover_qty

        info = self._market_info(symbol)
        rows = [o for o in storage.list_open_orders(self.conn) if o.get("signal_id") == signal_id]
        sl_rows = [o for o in rows if str(o.get("leg") or "").lower() == "sl"]
        tp_rows = [o for o in rows if _tp_leg_index(str(o.get("leg") or "")) is not None]
        out: dict[str, Any] = {"stop": False, "tps": False}
        close_side: OrderSide = "sell" if side == "long" else "buy"
        reduce_only = self.config.exchange.market_type == "usdt_swap"

        # Take profits
        existing = [
            (
                _tp_leg_index(str(o["leg"])) or 0,
                float(o.get("qty") or 0.0),
                float(o.get("price") or 0.0),
            )
            for o in tp_rows
        ]
        planned = plan_tp_resize(existing, new_qty, info)
        if planned:
            placed: list[str] = []
            failed = False
            for tp in planned:
                cid = next_client_order_id(self.conn, signal_id, f"tp{tp.leg_index}")
                try:
                    order = self.adapter.place_take_profit(
                        symbol,
                        close_side,
                        tp.qty,
                        tp.price,
                        client_order_id=cid,
                        reduce_only=reduce_only,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error("TP resize placement failed signal=%s: %s", signal_id, exc)
                    failed = True
                    break
                remember_order(
                    self.conn,
                    client_order_id=cid,
                    exchange_order_id=str(order.get("id")) if order.get("id") else None,
                    signal_id=signal_id,
                    leg=f"tp{tp.leg_index}",
                    symbol=symbol,
                    side=close_side,
                    status=str(order.get("status") or "open"),
                    qty=tp.qty,
                    price=tp.price,
                )
                placed.append(cid)
            if failed:
                new_rows = [
                    r
                    for r in storage.list_open_orders(self.conn)
                    if str(r["client_order_id"]) in placed
                ]
                self._cancel_order_rows(new_rows, symbol=symbol)
                storage.append_risk_audit(
                    self.conn, action="tp_resize_failed", detail=f"signal={signal_id}"
                )
            else:
                self._cancel_order_rows(tp_rows, symbol=symbol)
                out["tps"] = True
                storage.append_risk_audit(
                    self.conn,
                    action="tp_resized",
                    detail=f"signal={signal_id} qty={new_qty} legs={len(planned)}",
                )

        # Stop-loss: keep it exactly covering the remaining position.
        want = stop_cover_qty(new_qty, info)
        big = [o for o in sl_rows if float(o.get("qty") or 0.0) > want * (1 + 1e-9)]
        if big:
            stop_px = float(big[-1].get("price") or 0.0)
            if stop_px > 0:
                ok = repair_stop_if_missing(
                    self.conn,
                    self.adapter,
                    signal_id=signal_id,
                    symbol=symbol,
                    side=side,
                    qty=new_qty,
                    stop_price=stop_px,
                    info=info,
                )
                if ok:
                    old_cids = {str(r.get("client_order_id") or "") for r in sl_rows}
                    new_rows = [
                        o
                        for o in storage.list_open_orders(self.conn)
                        if o.get("signal_id") == signal_id
                        and str(o.get("leg") or "").lower() == "sl"
                        and str(o.get("client_order_id") or "") not in old_cids
                    ]
                    confirmed = bool(new_rows) and all(
                        self._stop_exchange_confirmed(
                            str(row.get("client_order_id") or ""),
                            symbol=symbol,
                        )
                        for row in new_rows
                    )
                    if confirmed:
                        self._cancel_order_rows(sl_rows, symbol=symbol)
                        out["stop"] = True
                        out["exchange_confirmed"] = True
                    else:
                        storage.append_risk_audit(
                            self.conn,
                            action="sl_replace_unconfirmed",
                            detail=f"signal={signal_id} kept_old=1",
                        )
                        out["exchange_confirmed"] = False
        return out

    def handle_move_stop(self, signal: NormalizedSignal) -> dict[str, Any]:
        """Tighten-only mirror of MTB ``sl`` onto the venue working stop.

        Place the new reduce-only stop first, verify it via clientOid, then cancel
        the old stop (verified). Never loosen; never leave the position unprotected.
        """
        signal = self._venue_signal(signal)
        if signal.sl is None:
            return {"ok": False, "reason": "no_sl_price"}
        symbol = self._symbol_by_signal.get(signal.id) or signal_to_ccxt_symbol(signal.symbol)
        if not symbol:
            return {"ok": False, "reason": "no_symbol"}
        new_sl = float(signal.sl)
        pos = storage.get_position(self.conn, signal.id)
        entry_pending = any(
            o.get("signal_id") == signal.id
            and str(o.get("leg") or "").lower().startswith("entry")
            and str(o.get("status") or "").lower() in ("open", "partial", "submitted", "unknown")
            for o in storage.list_open_orders(self.conn)
        )
        if not pos or float(pos.get("qty") or 0) <= 0:
            if entry_pending:
                return self._record_pending_stop_revision(signal, new_sl=new_sl)
            storage.append_risk_audit(
                self.conn,
                action="move_stop_recorded_flat",
                detail=f"signal={signal.id} sl={new_sl}",
            )
            return {"ok": True, "reason": "recorded_flat", "stop": new_sl}

        qty = float(pos["qty"])
        side = pos.get("side") or signal.side
        if side not in ("long", "short"):
            return {"ok": False, "reason": "unknown_side"}
        old_stops = [
            o
            for o in storage.list_open_orders(self.conn)
            if o.get("signal_id") == signal.id and str(o.get("leg") or "").lower() == "sl"
        ]
        current_sl = None
        if old_stops:
            try:
                current_sl = float(old_stops[-1].get("price") or 0.0) or None
            except (TypeError, ValueError):
                current_sl = None
        info = self._market_info(symbol)
        tick = 0.0
        if info is not None:
            from signalpilot.exchange.precision import market_price_step

            step = market_price_step(info)
            if step is not None and float(step) > 0:
                tick = float(step)
        if tick <= 0:
            tick = 1e-12 * max(1.0, abs(current_sl or new_sl))
        if current_sl is not None and abs(new_sl - current_sl) <= tick:
            return {"ok": True, "reason": "sl_unchanged", "stop": current_sl}
        initial = signal.initial_sl
        if initial is None:
            initial = current_sl
        guard = _stop_move_allowed(
            side=str(side), new_sl=new_sl, current_sl=current_sl, initial_sl=initial
        )
        if guard is not None:
            logger.info(
                "move_stop rejected signal=%s reason=%s new=%s current=%s initial=%s",
                signal.id,
                guard,
                new_sl,
                current_sl,
                initial,
            )
            storage.append_risk_audit(
                self.conn,
                action="move_stop_rejected",
                detail=f"signal={signal.id} reason={guard} new={new_sl}",
            )
            return {"ok": False, "reason": guard}
        # Strictly tighter than current (tick already excluded equals).
        if current_sl is not None:
            tighter = (
                new_sl > float(current_sl) + tick
                if side == "long"
                else new_sl < float(current_sl) - tick
            )
            if not tighter:
                storage.append_risk_audit(
                    self.conn,
                    action="move_stop_rejected",
                    detail=f"signal={signal.id} reason=sl_loosens new={new_sl}",
                )
                return {"ok": False, "reason": "sl_loosens"}
        entry_px = float(pos.get("entry_price") or signal.entry or 0.0)
        if entry_px > 0:
            # Allow BE at entry (±1 tick); reject stops on the wrong side of entry.
            if side == "long" and new_sl > entry_px + tick:
                mark = self._mark_price(symbol)
                if mark is None or new_sl > float(mark) + tick:
                    storage.append_risk_audit(
                        self.conn,
                        action="move_stop_rejected",
                        detail=f"signal={signal.id} reason=sl_wrong_side new={new_sl}",
                    )
                    return {"ok": False, "reason": "sl_wrong_side"}
            if side == "short" and new_sl < entry_px - tick:
                mark = self._mark_price(symbol)
                if mark is None or new_sl < float(mark) - tick:
                    storage.append_risk_audit(
                        self.conn,
                        action="move_stop_rejected",
                        detail=f"signal={signal.id} reason=sl_wrong_side new={new_sl}",
                    )
                    return {"ok": False, "reason": "sl_wrong_side"}

        from signalpilot.execution.protective_plan import stop_cover_qty

        close_side: OrderSide = "sell" if side == "long" else "buy"
        cover_qty = stop_cover_qty(qty, info)
        cid = next_client_order_id(self.conn, signal.id, "sl")
        try:
            with adapter_order_lock():
                order = self.adapter.place_protective_stop(
                    symbol,
                    close_side,
                    cover_qty,
                    new_sl,
                    client_order_id=cid,
                    reduce_only=self.config.exchange.market_type == "usdt_swap",
                )
        except Exception as exc:
            logger.error("move_stop place failed signal=%s: %s", signal.id, exc)
            self.emergency.trigger(
                EmergencyLevel.level_1,
                reason="move_stop_failed",
                detail=signal.id,
                trigger_key=f"move_stop_failed:{signal.id}",
            )
            return {"ok": False, "reason": "sl_placement_failed"}

        exch_id = None
        status = "open"
        if isinstance(order, dict):
            if order.get("id"):
                exch_id = str(order.get("id"))
            status = str(order.get("status") or "open")
        remember_order(
            self.conn,
            client_order_id=cid,
            exchange_order_id=exch_id,
            signal_id=signal.id,
            leg="sl",
            symbol=symbol,
            side=close_side,
            status=status,
            qty=cover_qty,
            price=new_sl,
        )
        old_cid = str(old_stops[-1].get("client_order_id") or "") if old_stops else ""
        if not self._verify_stop_live(cid, symbol=symbol, probe_cid=old_cid or None):
            storage.append_risk_audit(
                self.conn,
                action="move_stop_verify_failed",
                detail=f"signal={signal.id} cid={cid}",
            )
            self.emergency.trigger(
                EmergencyLevel.level_1,
                reason="move_stop_verify_failed",
                detail=signal.id,
                trigger_key=f"move_stop_verify_failed:{signal.id}",
            )
            return {"ok": False, "reason": "sl_verify_failed"}

        exchange_confirmed = self._stop_exchange_confirmed(
            cid, symbol=symbol, placement=order if isinstance(order, dict) else None
        )
        if old_stops and not exchange_confirmed:
            storage.append_risk_audit(
                self.conn,
                action="move_stop_unconfirmed",
                detail=f"signal={signal.id} kept_old=1 cid={cid} locally_requested=1",
            )
            return {
                "ok": False,
                "reason": "sl_unconfirmed",
                "exchange_confirmed": False,
                "stop": new_sl,
            }

        cancel_ok = self._cancel_stops_verified(old_stops, symbol=symbol) if old_stops else True
        if not cancel_ok:
            storage.append_risk_audit(
                self.conn,
                action="move_stop_old_cancel_pending",
                detail=f"signal={signal.id} kept_new={cid}",
            )
            # One alert; reconciler retries surplus old SL cancels next cycle.
            alerts = self.trade_alerts
            if alerts is not None:
                try:
                    from signalpilot.notify import templates as tpl
                    from signalpilot.notify.telegram_lang import alert_lang_for_config

                    lang = alert_lang_for_config(self.config)
                    text = tpl.render_move_stop_old_cancel_pending(
                        signal_id=signal.id,
                        symbol=symbol,
                        lang=lang,
                    )
                    alerts.alert(
                        "move_stop_old_cancel_pending",
                        signal.id,
                        text,
                        extra="pending",
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "move_stop cancel-pending alert failed signal=%s: %s",
                        signal.id,
                        exc,
                    )
        storage.upsert_position(
            self.conn,
            signal_id=signal.id,
            symbol=symbol,
            side=str(side),
            qty=qty,
            entry_price=pos.get("entry_price"),
            status=pos.get("status") or "open",
            has_stop=True,
        )
        to_be = bool(signal.stop_moved_to_be) or (
            signal.sl_updated_at is not None
            and entry_px > 0
            and abs(new_sl - entry_px) <= max(tick, 1e-9 * max(1.0, entry_px))
        )
        if to_be:
            self.on_breakeven(signal.id)
        storage.append_risk_audit(
            self.conn,
            action="move_stop",
            detail=(
                f"signal={signal.id} old={current_sl} new={new_sl} be={to_be} "
                f"exchange_confirmed={1 if exchange_confirmed else 0}"
            ),
        )
        self._trade_alert_sl_moved(
            signal_id=signal.id,
            symbol=symbol,
            side=str(side),
            old_sl=current_sl,
            new_sl=new_sl,
            to_breakeven=to_be,
        )
        return {"ok": True, "stop": new_sl, "breakeven": to_be, "old_cancel_ok": cancel_ok}

    def _mark_price(self, symbol: str) -> float | None:
        fetch = getattr(self.adapter, "fetch_ticker", None)
        if not callable(fetch):
            return None
        try:
            tick = fetch(symbol)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(tick, dict):
            return None
        for key in ("last", "mark", "close", "bid", "ask"):
            try:
                val = float(tick.get(key))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if val > 0:
                return val
        return None

    def _verify_stop_live(
        self,
        client_order_id: str,
        *,
        symbol: str | None,
        probe_cid: str | None = None,
    ) -> bool:
        fetch = getattr(self.adapter, "fetch_order", None)
        if not callable(fetch):
            return False
        try:
            remote = fetch("", symbol, client_order_id=client_order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("move_stop fetch_order failed cid=%s: %s", client_order_id, exc)
            return False
        if remote is None:
            # Blind adapters (fetch always None) may continue on the local row,
            # but that is never labeled exchange-confirmed and must not cancel
            # an existing venue stop.
            if probe_cid and probe_cid != client_order_id:
                try:
                    probe = fetch("", symbol, client_order_id=probe_cid)
                except Exception:  # noqa: BLE001
                    probe = None
                if probe is not None:
                    return False
            return find_existing(self.conn, client_order_id) is not None
        status = str(remote.get("status") or "").lower()
        if status in ("canceled", "cancelled", "rejected", "expired", "closed"):
            # "closed" on a stop usually means filled — still protective action happened.
            if status == "closed" and float(remote.get("filled") or 0) > 0:
                return True
            return False
        return True

    @staticmethod
    def _exchange_stop_acked(payload: object) -> bool:
        """True when a venue/adapter payload is a genuine live stop ack.

        Accepts an exchange order id and/or an active stop status. Empty dicts,
        canceled/rejected rows, and local-only placeholders do not count.
        """
        if not isinstance(payload, dict) or not payload:
            return False
        status = str(payload.get("status") or "").lower()
        if status in ("canceled", "cancelled", "rejected", "expired"):
            return False
        if payload.get("isActive") is False and status not in (
            "open",
            "new",
            "live",
            "active",
            "untriggered",
        ):
            return False
        oid = payload.get("id") or payload.get("orderId") or payload.get("exchange_order_id")
        live = status in ("open", "new", "live", "active", "untriggered")
        if payload.get("isActive") is True or str(payload.get("isActive") or "").lower() in (
            "true",
            "1",
        ):
            live = True
        if live:
            return True
        if oid:
            return True
        return False

    def _stop_exchange_confirmed(
        self,
        client_order_id: str,
        *,
        symbol: str | None,
        placement: object = None,
    ) -> bool:
        """True only when the venue reports the stop as live. Local rows do not count."""
        fetch = getattr(self.adapter, "fetch_order", None)
        if not callable(fetch) or not client_order_id:
            return self._exchange_stop_acked(placement)
        try:
            remote = fetch("", symbol, client_order_id=client_order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("stop confirm fetch failed cid=%s: %s", client_order_id, exc)
            remote = None
        if isinstance(remote, dict) and remote:
            return self._exchange_stop_acked(remote)
        # Lookup miss / empty mock body: a placement response with order id or
        # active status is still a genuine exchange ack. Local remember_order
        # rows without that ack stay unconfirmed.
        return self._exchange_stop_acked(placement)

    def _cancel_stops_verified(
        self, rows: list[dict[str, Any]], *, symbol: str | None = None
    ) -> bool:
        """Cancel old SL rows and confirm they are gone; leave new stop untouched."""
        all_ok = True
        for order in rows:
            cid = str(order.get("client_order_id") or "")
            leg = str(order.get("leg") or "").lower()
            try:
                with adapter_order_lock():
                    self.adapter.cancel_order(
                        str(order.get("exchange_order_id") or ""),
                        order.get("symbol") or symbol,
                        client_order_id=cid,
                        stop=is_stop_or_tp_leg(leg),
                    )
            except Exception as exc:
                logger.warning("move_stop cancel %s failed: %s", cid, exc)
                all_ok = False
                continue
            still_live = False
            if self.adapter.supports_client_order_id() and cid:
                try:
                    remote = self.adapter.fetch_order(
                        str(order.get("exchange_order_id") or ""),
                        order.get("symbol") or symbol,
                        client_order_id=cid,
                    )
                    if remote is not None:
                        st = str(remote.get("status") or "").lower()
                        if st in ("open", "new", "live", "active", "partial", "partially_filled"):
                            still_live = True
                except Exception as exc:  # noqa: BLE001
                    logger.warning("move_stop cancel verify %s failed: %s", cid, exc)
                    still_live = True
            if still_live:
                all_ok = False
                continue
            remember_order(
                self.conn,
                client_order_id=cid,
                exchange_order_id=order.get("exchange_order_id"),
                signal_id=order.get("signal_id"),
                leg=order.get("leg") or "",
                symbol=order.get("symbol") or symbol,
                side=order.get("side"),
                status="cancelled",
                qty=order.get("qty"),
                filled=order.get("filled"),
                price=order.get("price"),
            )
        return all_ok

    def retry_surplus_stop_cancels(self) -> int:
        """Cancel older open SL legs when more than one remains for a held signal.

        After ``handle_move_stop`` places the new stop first, a failed old-cancel
        leaves two reduce-only stops briefly. Reconciler retries until only the
        newest clientOid remains.
        """
        import re

        by_sid: dict[str, list[dict[str, Any]]] = {}
        for order in storage.list_open_orders(self.conn):
            if str(order.get("leg") or "").lower() != "sl":
                continue
            if str(order.get("status") or "").lower() not in (
                "open",
                "partial",
                "submitted",
                "unknown",
            ):
                continue
            sid = str(order.get("signal_id") or "")
            if not sid:
                continue
            by_sid.setdefault(sid, []).append(order)

        def _seq(cid: str) -> int:
            match = re.search(r"(\d+)$", cid)
            return int(match.group(1)) if match else -1

        cancelled = 0
        for sid, rows in by_sid.items():
            if len(rows) < 2:
                continue
            pos = storage.get_position(self.conn, sid)
            if not storage.is_position_open(pos):
                continue
            ordered = sorted(rows, key=lambda r: _seq(str(r.get("client_order_id") or "")))
            keep = ordered[-1]
            old = ordered[:-1]
            symbol = str(keep.get("symbol") or (pos or {}).get("symbol") or "") or None
            if self._cancel_stops_verified(old, symbol=symbol):
                cancelled += len(old)
                storage.append_risk_audit(
                    self.conn,
                    action="move_stop_old_cancel_retry_ok",
                    detail=f"signal={sid} kept={keep.get('client_order_id')} n={len(old)}",
                )
            else:
                storage.append_risk_audit(
                    self.conn,
                    action="move_stop_old_cancel_retry_pending",
                    detail=f"signal={sid} kept={keep.get('client_order_id')}",
                )
        return cancelled

    def _record_pending_stop_revision(
        self, signal: NormalizedSignal, *, new_sl: float
    ) -> dict[str, Any]:
        """Entry still resting: keep planned SL if the revision is strictly tighter."""
        side = signal.side
        if side not in ("long", "short"):
            return {"ok": False, "reason": "unknown_side"}
        planned = signal.initial_sl if signal.initial_sl is not None else None
        raw = storage.latest_signal_payload(self.conn, signal.id)
        current_planned = planned
        if raw:
            try:
                existing = NormalizedSignal.model_validate_json(raw)
                current_planned = (
                    existing.sl
                    if existing.sl is not None
                    else (existing.initial_sl if existing.initial_sl is not None else planned)
                )
            except Exception:  # noqa: BLE001
                current_planned = planned
        initial = signal.initial_sl if signal.initial_sl is not None else current_planned
        guard = _stop_move_allowed(
            side=str(side),
            new_sl=new_sl,
            current_sl=float(current_planned) if current_planned is not None else None,
            initial_sl=float(initial) if initial is not None else None,
        )
        if guard is not None:
            storage.append_risk_audit(
                self.conn,
                action="move_stop_pending_rejected",
                detail=f"signal={signal.id} reason={guard} new={new_sl}",
            )
            return {"ok": False, "reason": guard}
        if current_planned is not None:
            tick = 1e-12 * max(1.0, abs(float(current_planned)))
            tighter = (
                new_sl > float(current_planned) + tick
                if side == "long"
                else new_sl < float(current_planned) - tick
            )
            if not tighter:
                return {"ok": True, "reason": "pending_sl_unchanged", "stop": current_planned}
        # Persist tighter planned SL onto the latest queue payload when present.
        if raw:
            try:
                existing = NormalizedSignal.model_validate_json(raw)
                updated = existing.model_copy(
                    update={
                        "sl": new_sl,
                        "stop_moved_to_be": signal.stop_moved_to_be,
                        "sl_updated_at": signal.sl_updated_at,
                    }
                )
                from datetime import UTC, datetime

                self.conn.execute(
                    "UPDATE signal_queue SET payload_json = ?, updated_at = ? "
                    "WHERE id = ("
                    "SELECT id FROM signal_queue WHERE signal_id = ? ORDER BY id DESC LIMIT 1"
                    ")",
                    (
                        updated.model_dump_json(),
                        datetime.now(UTC).isoformat(),
                        signal.id,
                    ),
                )
                self.conn.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("pending SL payload update failed signal=%s: %s", signal.id, exc)
        storage.append_risk_audit(
            self.conn,
            action="move_stop_pending_recorded",
            detail=f"signal={signal.id} sl={new_sl}",
        )
        return {"ok": True, "reason": "pending_sl_updated", "stop": new_sl}

    def _trade_alert_sl_moved(
        self,
        *,
        signal_id: str,
        symbol: str,
        side: str,
        old_sl: float | None,
        new_sl: float,
        to_breakeven: bool,
    ) -> None:
        alerts = self.trade_alerts
        if alerts is None:
            return
        try:
            fn = getattr(alerts, "sl_moved", None)
            if callable(fn):
                fn(
                    signal_id=signal_id,
                    symbol=symbol,
                    side=side,
                    old_sl=old_sl,
                    new_sl=new_sl,
                    to_breakeven=to_breakeven,
                )
                return
            from signalpilot.notify import templates as tpl

            text = tpl.render_sl_moved(
                signal_id=signal_id,
                symbol=symbol,
                side=side,
                old_sl=old_sl,
                new_sl=new_sl,
                to_breakeven=to_breakeven,
                lang=str(getattr(alerts, "_lang_code", lambda: "en")()),
            )
            alerts.alert(
                "sl_moved",
                signal_id,
                text,
                extra=f"{new_sl}",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("trade alert sl_moved failed signal=%s: %s", signal_id, exc)

    def handle_signal_update(self, signal: NormalizedSignal) -> dict[str, Any]:
        """Revision stream for an open position: never edit TPs; follow tighter SL only.

        MTB never revises TP prices after creation. A level mismatch is logged at
        debug only — never order edits, alerts, or skip-state resets.
        """
        signal = self._venue_signal(signal)
        pos = storage.get_position(self.conn, signal.id)
        if not storage.is_position_open(pos):
            return {"ok": True, "action": "ignored_no_position"}
        placed = [
            o
            for o in storage.list_open_orders(self.conn)
            if o.get("signal_id") == signal.id and str(o.get("leg") or "").lower().startswith("tp")
        ]
        placed_px = sorted(float(o["price"]) for o in placed if o.get("price") is not None)
        new_px = sorted(float(tp.price) for tp in signal.tps if tp.price is not None)
        if (
            new_px
            and placed_px
            and (
                len(new_px) != len(placed_px)
                or any(
                    abs(a - b) > 1e-9 * max(1.0, abs(a))
                    for a, b in zip(new_px, placed_px, strict=True)
                )
            )
        ):
            logger.debug(
                "revision tps differ from placed legs for signal=%s; ignoring "
                "(placed=%s revision=%s)",
                signal.id,
                placed_px,
                new_px,
            )
        out: dict[str, Any] = {
            "ok": True,
            "action": "update",
            "tps_kept": True,
        }
        remaining = signal.remaining_size
        if remaining is not None and storage.is_position_open(pos):
            qty = float(pos.get("qty") or 0.0)
            frac = float(remaining)
            if frac > 1.0:
                target = frac
            else:
                target = qty * max(0.0, min(1.0, frac)) if frac < 1.0 - 1e-12 else qty
            if qty > 0 and target + 1e-12 < qty:
                reduce_pct = max(0.0, min(100.0, (1.0 - (target / qty)) * 100.0))
                reduced = self.handle_reduce(signal, reduce_pct=reduce_pct)
                out["partial_exit"] = reduced
                if not reduced.get("ok"):
                    out["ok"] = False
                    out["reason"] = reduced.get("reason")
        if signal.sl is not None:
            move = self.handle_move_stop(signal)
            out["move_stop"] = move
            if not move.get("ok") and move.get("reason") not in (
                "sl_widens_initial",
                "sl_loosens",
                "sl_unchanged",
                "sl_wrong_side",
                "no_position",
                "recorded_flat",
                "pending_sl_unchanged",
            ):
                out["ok"] = bool(move.get("ok"))
                out["reason"] = move.get("reason")
        return out

    def _cancel_signal_orders(
        self, signal_id: str, *, legs: Literal["all", "entry", "protective"] = "all"
    ) -> dict[str, float]:
        """Cancel open legs; capture fills that race with cancel (§19.27).

        ``legs="entry"`` cancels only entry orders (stops new fills before a close);
        ``legs="protective"`` cancels only SL/TP legs (after the position is flat).
        """
        captured: dict[str, float] = {"entry_filled": 0.0}
        for order in storage.list_open_orders(self.conn):
            if order.get("signal_id") != signal_id:
                continue
            cid = str(order["client_order_id"])
            sym = order.get("symbol")
            leg = str(order.get("leg") or "").lower()
            is_entry = leg.startswith("entry")
            if legs == "entry" and not is_entry:
                continue
            if legs == "protective" and is_entry:
                continue
            before_filled = float(order.get("filled") or 0.0)
            if self.adapter.supports_client_order_id():
                try:
                    remote = self.adapter.fetch_order(
                        str(order.get("exchange_order_id") or ""), sym, client_order_id=cid
                    )
                    if remote is not None:
                        before_filled = float(remote.get("filled") or before_filled)
                except Exception:
                    pass
            try:
                with adapter_order_lock():
                    self.adapter.cancel_order(
                        str(order.get("exchange_order_id") or ""),
                        sym,
                        client_order_id=cid,
                        stop=is_stop_or_tp_leg(leg),
                    )
                self._record_order_event(
                    intent="cancel",
                    outcome="success",
                    signal_id=order.get("signal_id"),
                    symbol=sym,
                    side=order.get("side"),
                    leg=leg,
                    client_order_id=cid,
                    exchange_order_id=order.get("exchange_order_id"),
                )
            except Exception as exc:
                logger.warning("cancel failed %s: %s", cid, exc)
                from signalpilot.exchange.venue_error import parse_from_exception

                info = parse_from_exception(exc)
                self._record_order_event(
                    intent="cancel",
                    outcome="failure",
                    signal_id=order.get("signal_id"),
                    symbol=sym,
                    side=order.get("side"),
                    leg=leg,
                    client_order_id=cid,
                    exchange_order_id=order.get("exchange_order_id"),
                    venue_code=info.official_code,
                    venue_message=info.message,
                    request_id=info.request_id,
                    http_status=info.http_status,
                    detail=info.safe_text,
                )
            after_filled = before_filled
            after_status = "canceled"
            if self.adapter.supports_client_order_id():
                try:
                    remote = self.adapter.fetch_order(
                        str(order.get("exchange_order_id") or ""), sym, client_order_id=cid
                    )
                    if remote is not None:
                        after_filled = float(remote.get("filled") or after_filled)
                        after_status = str(remote.get("status") or after_status)
                except Exception:
                    pass
            local_status = local_order_status(after_status, filled=after_filled)
            remember_order(
                self.conn,
                client_order_id=cid,
                exchange_order_id=order.get("exchange_order_id"),
                signal_id=order.get("signal_id"),
                leg=order.get("leg") or "",
                symbol=sym,
                side=order.get("side"),
                status=local_status,
                qty=order.get("qty"),
                filled=after_filled,
                price=order.get("price"),
            )
            if leg == "entry":
                captured["entry_filled"] = max(captured["entry_filled"], after_filled)
        return captured

    def _cancel_order_rows(self, rows: list[dict[str, Any]], *, symbol: str | None = None) -> None:
        """Cancel specific local order rows on the venue and mark them cancelled locally."""
        for order in rows:
            cid = str(order.get("client_order_id") or "")
            leg = str(order.get("leg") or "").lower()
            try:
                with adapter_order_lock():
                    self.adapter.cancel_order(
                        str(order.get("exchange_order_id") or ""),
                        order.get("symbol") or symbol,
                        client_order_id=cid,
                        stop=is_stop_or_tp_leg(leg),
                    )
            except Exception as exc:
                logger.warning("cancel %s failed: %s", cid, exc)
                continue
            remember_order(
                self.conn,
                client_order_id=cid,
                exchange_order_id=order.get("exchange_order_id"),
                signal_id=order.get("signal_id"),
                leg=order.get("leg") or "",
                symbol=order.get("symbol") or symbol,
                side=order.get("side"),
                status="cancelled",
                qty=order.get("qty"),
                filled=order.get("filled"),
                price=order.get("price"),
            )

    def handle_site_cancel_or_expire(self, signal: NormalizedSignal) -> dict[str, Any]:
        """Handle MTB ``cancelled`` / ``expired``.

        * Pending (unfilled) entry → cancel resting entry + protective legs, one alert.
        * Partially filled resting entry → cancel remainder, keep/verify protection, alert.
        * Open position → alert only; keep protection (``honor_site_close`` is for
          ``closed`` only; no blind flatten).
        """
        signal = self._venue_signal(signal)
        status = str(signal.status or "").lower()
        if status not in ("cancelled", "expired"):
            return {"ok": False, "reason": "not_cancel_or_expire"}
        symbol = self._symbol_by_signal.get(signal.id) or signal_to_ccxt_symbol(signal.symbol)
        pos = storage.get_position(self.conn, signal.id)
        open_pos = storage.is_position_open(pos)
        has_entry = any(
            o.get("signal_id") == signal.id and str(o.get("leg") or "").lower().startswith("entry")
            for o in storage.list_open_orders(self.conn)
        )
        filled_entry = 0.0
        for o in storage.list_open_orders(self.conn):
            if o.get("signal_id") != signal.id:
                continue
            if not str(o.get("leg") or "").lower().startswith("entry"):
                continue
            filled_entry = max(filled_entry, float(o.get("filled") or 0.0))
        if open_pos or (pos is not None and float(pos.get("qty") or 0.0) > 0):
            # Open exposure: alert, keep protection.
            self._alert_site_cancel_or_expire(signal, symbol, kind="open_kept")
            storage.append_risk_audit(
                self.conn,
                action=f"site_{status}_open_kept",
                detail=f"signal={signal.id}",
            )
            return {"ok": True, "action": "alert_keep_protection", "status": status}

        if has_entry and filled_entry > 1e-12:
            # Partial fill: cancel resting remainder, verify protection for filled qty.
            self._cancel_signal_orders(signal.id, legs="entry")
            if symbol and signal.side in ("long", "short"):
                self.protect_entry_fill(
                    signal.id, symbol, filled_entry, float(signal.entry or 0.0) or 0.0
                )
            self._alert_site_cancel_or_expire(signal, symbol, kind="partial_remainder_cancelled")
            storage.append_risk_audit(
                self.conn,
                action=f"site_{status}_partial_remainder_cancelled",
                detail=f"signal={signal.id} filled={filled_entry}",
            )
            return {"ok": True, "action": "cancel_remainder_keep_filled", "status": status}

        # Pending / unfilled (or nothing local): cancel any resting legs and record.
        self._cancel_signal_orders(signal.id, legs="all")
        self.on_closed(signal.id)
        storage.mark_signal_locally_closed(self.conn, signal.id)
        self._symbol_by_signal.pop(signal.id, None)
        self._alert_site_cancel_or_expire(signal, symbol, kind="pending_cancelled")
        storage.append_risk_audit(
            self.conn,
            action=f"site_{status}_pending_cancelled",
            detail=f"signal={signal.id}",
        )
        return {"ok": True, "action": "cancel_pending", "status": status}

    def _alert_site_cancel_or_expire(
        self, signal: NormalizedSignal, symbol: str | None, *, kind: str
    ) -> None:
        alerts = self.trade_alerts
        if alerts is None or not self.config.notifications.trade_alerts:
            return
        from signalpilot.notify import templates as tpl
        from signalpilot.notify.telegram_lang import alert_lang_for_config

        lang = alert_lang_for_config(self.config)
        status = str(signal.status or "cancelled")
        text = tpl.render_site_cancel_or_expire(
            signal_id=signal.id,
            symbol=symbol or signal.symbol or "?",
            side=signal.side,
            status=status,
            kind=kind,
            lang=lang,
        )
        try:
            alerts.alert(f"site_{status}", signal.id, text, extra=kind)
        except Exception as exc:  # noqa: BLE001
            logger.warning("site cancel/expire alert failed signal=%s: %s", signal.id, exc)

    def handle_site_close(
        self, signal: NormalizedSignal, *, inferred: bool = False, force: bool = False
    ) -> dict[str, Any]:
        signal = self._venue_signal(signal)
        if str(signal.status or "").lower() in ("cancelled", "expired") and not force:
            return self.handle_site_cancel_or_expire(signal)
        if not force and not self.config.exits.honor_site_close and not self._follow_api():
            return {"ok": False, "reason": "honor_site_close_false"}
        symbol = self._symbol_by_signal.get(signal.id) or signal_to_ccxt_symbol(signal.symbol)
        if not symbol:
            self.on_closed(signal.id)
            return {"ok": True, "reason": "no_local_symbol"}

        # Order matters for safety: stop new entry fills first, flatten, and only
        # then cancel SL/TP. If the flatten fails the position keeps its stop.
        captured = self._cancel_signal_orders(signal.id, legs="entry")

        pos = storage.get_position(self.conn, signal.id)
        qty = float(pos["qty"]) if pos else 0.0
        if qty <= 0 and captured["entry_filled"] > 0:
            qty = captured["entry_filled"]
            if not pos:
                storage.upsert_position(
                    self.conn,
                    signal_id=signal.id,
                    symbol=symbol,
                    side=signal.side,
                    qty=qty,
                    entry_price=signal.entry,
                    status="open",
                    has_stop=False,
                )
                pos = storage.get_position(self.conn, signal.id)
        side = (pos or {}).get("side") or signal.side
        if qty > 0 and side in ("long", "short"):
            close_side: OrderSide = "sell" if side == "long" else "buy"
            # Fresh id per attempt: a retried close must not reuse a clientOid.
            cid = next_client_order_id(self.conn, signal.id, "close")
            try:
                self.adapter.create_order(
                    symbol,
                    close_side,
                    "market",
                    qty,
                    client_order_id=cid,
                    reduce_only=self.config.exchange.market_type == "usdt_swap",
                    params={"signal_price": signal.entry},
                )
            except Exception as exc:
                logger.error("site close flatten failed signal=%s: %s", signal.id, exc)
                from signalpilot.exchange.venue_error import parse_from_exception

                info = parse_from_exception(exc)
                self._record_order_event(
                    intent="close",
                    outcome="failure",
                    signal_id=signal.id,
                    symbol=symbol,
                    side=close_side,
                    leg="close",
                    client_order_id=cid,
                    qty=qty,
                    venue_code=info.official_code,
                    venue_message=info.message,
                    request_id=info.request_id,
                    http_status=info.http_status,
                    detail=info.safe_text,
                )
                storage.append_risk_audit(
                    self.conn,
                    action="close_failed_protection_kept",
                    detail=f"signal={signal.id} reason={info.safe_text}"[:500],
                )
                return {
                    "ok": False,
                    "reason": str(exc),
                    "inferred": inferred,
                    "protection_kept": True,
                }
            self._record_order_event(
                intent="close",
                outcome="success",
                signal_id=signal.id,
                symbol=symbol,
                side=close_side,
                leg="close",
                client_order_id=cid,
                qty=qty,
            )

        self._cancel_signal_orders(signal.id, legs="protective")
        storage.upsert_position(
            self.conn,
            signal_id=signal.id,
            symbol=symbol,
            side=side if isinstance(side, str) else None,
            qty=0.0,
            entry_price=(pos or {}).get("entry_price"),
            status="closed",
            has_stop=False,
        )
        self.on_closed(signal.id)
        self._symbol_by_signal.pop(signal.id, None)
        storage.mark_signal_locally_closed(self.conn, signal.id)
        self.run_leftover_hygiene()
        return {"ok": True, "inferred": inferred}

    # -- MYT-40 pilot: auto BE + traded-through requote --------------------------------

    def pilot_myt40_tick(self) -> list[tuple[str, str]]:
        """Tighten stops at +R and requote resting limits the market traded through."""
        if self.state != ProcessState.running:
            return []
        if not (
            self.config.sl.auto_be_protect_enabled
            or self.config.entry.requote_traded_through_enabled
        ):
            return []
        out: list[tuple[str, str]] = []
        out.extend(self._pilot_auto_be_protect_tick())
        out.extend(self._pilot_entry_requote_tick())
        return out

    def _pilot_auto_be_protect_tick(self) -> list[tuple[str, str]]:
        from signalpilot.execution import pilot_myt40 as p40

        events: list[tuple[str, str]] = []
        if not self.config.sl.auto_be_protect_enabled:
            return events
        for pos in storage.list_open_positions(self.conn):
            if not storage.is_position_open(pos):
                continue
            sid = str(pos.get("signal_id") or "")
            if not sid:
                continue
            signal = self._load_signal(sid)
            if signal is None:
                continue
            signal = self._venue_signal(signal)
            entry = float(pos.get("entry_price") or signal.entry or 0.0)
            side = str(pos.get("side") or signal.side or "")
            sym = str(pos.get("symbol") or self._symbol_by_signal.get(sid) or "")
            if entry <= 0 or side not in ("long", "short") or not sym:
                continue
            mark = self._mark_price(sym)
            if mark is None:
                continue
            initial = signal.initial_sl if signal.initial_sl is not None else signal.sl
            old_stops = [
                o
                for o in storage.list_open_orders(self.conn)
                if o.get("signal_id") == sid and str(o.get("leg") or "").lower() == "sl"
            ]
            current_sl = None
            if old_stops:
                try:
                    current_sl = float(old_stops[-1].get("price") or 0.0) or None
                except (TypeError, ValueError):
                    current_sl = None
            off = float(self.config.sl.be_offset_pct or 0.0) / 100.0
            be_price = entry * (1.0 + off) if side == "long" else entry * (1.0 - off)
            info = self._market_info(sym)
            snapped = snap_price_for_market(be_price, info, side=side, kind="stop")
            if snapped.ok and snapped.price is not None:
                be_price = snapped.price
            tick = 1e-12
            if info is not None:
                from signalpilot.exchange.precision import market_price_step

                step = market_price_step(info)
                if step is not None and float(step) > 0:
                    tick = float(step)
            book_pos = self.sizer.book.get(sid)
            breakeven_book = bool(book_pos and book_pos.breakeven)
            ready, _reason = p40.auto_be_protect_ready(
                config=self.config,
                side=side,
                entry=entry,
                mark=float(mark),
                initial_sl=float(initial) if initial is not None else None,
                current_sl=current_sl,
                be_price=float(be_price),
                tick=tick,
                already_done=p40.auto_be_protect_done(self.conn, sid),
                breakeven_book=breakeven_book,
            )
            if not ready:
                continue
            move_sig = signal.model_copy(update={"sl": float(be_price), "stop_moved_to_be": True})
            result = self.handle_move_stop(move_sig)
            if result.get("ok"):
                if not p40.auto_be_protect_done(self.conn, sid):
                    storage.append_risk_audit(
                        self.conn,
                        action=p40.AUTO_BE_AUDIT,
                        detail=f"signal={sid} stop={be_price} r_at={self.config.sl.auto_be_protect_at_r}",  # noqa: E501
                    )
                events.append(("auto_be_protect", sid))
        return events

    def _pilot_entry_requote_tick(self) -> list[tuple[str, str]]:
        from signalpilot.execution import pilot_myt40 as p40

        events: list[tuple[str, str]] = []
        if not self.config.entry.requote_traded_through_enabled:
            return events
        if str(self.config.entry.type).lower() != "limit":
            return events
        interval = float(self.config.entry.requote_traded_through_min_interval_seconds)
        for row in storage.list_open_orders(self.conn):
            leg = str(row.get("leg") or "").lower()
            if not leg.startswith("entry"):
                continue
            st = str(row.get("status") or "").lower()
            if st not in ("open", "partial", "submitted", "new", "created"):
                continue
            sid = str(row.get("signal_id") or "")
            sym = str(row.get("symbol") or "")
            if not sid or not sym:
                continue
            filled = float(row.get("filled") or 0.0)
            if filled > 1e-12:
                continue
            try:
                limit_px = float(row.get("price") or 0.0)
            except (TypeError, ValueError):
                continue
            if limit_px <= 0:
                continue
            signal = self._load_signal(sid)
            if signal is None:
                continue
            signal = self._venue_signal(signal)
            mark = self._mark_price(sym)
            if mark is None:
                continue
            rate_limited = p40.risk_audit_recent_for_signal(
                self.conn,
                p40.ENTRY_REQUOTE_AUDIT,
                sid,
                interval,
            )
            ok, skip = p40.requote_allowed(
                config=self.config,
                signal=signal,
                limit_price=limit_px,
                mark=float(mark),
                rate_limited=rate_limited,
            )
            if not ok:
                continue
            info = self._market_info(sym)
            snapped = snap_price_for_market(float(mark), info, side=signal.side, kind="limit_entry")
            if not snapped.ok or snapped.price is None:
                continue
            new_px = float(snapped.price)
            if abs(new_px - limit_px) <= 1e-12 * max(1.0, limit_px):
                continue
            qty = float(row.get("qty") or 0.0)
            if qty <= 0:
                continue
            side: OrderSide = "buy" if signal.side == "long" else "sell"
            old_cid = str(row["client_order_id"])
            try:
                with adapter_order_lock():
                    self.adapter.cancel_order(
                        str(row.get("exchange_order_id") or ""),
                        sym,
                        client_order_id=old_cid,
                        stop=False,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("entry requote cancel failed signal=%s: %s", sid, exc)
                continue
            remember_order(
                self.conn,
                client_order_id=old_cid,
                exchange_order_id=row.get("exchange_order_id"),
                signal_id=sid,
                leg=row.get("leg") or "entry",
                symbol=sym,
                side=row.get("side"),
                status="cancelled",
                qty=row.get("qty"),
                filled=filled,
                price=limit_px,
            )
            new_cid = next_client_order_id(self.conn, sid, "entry")
            try:
                with adapter_order_lock():
                    order = self.adapter.create_order(
                        sym,
                        side,
                        "limit",
                        qty,
                        new_px,
                        client_order_id=new_cid,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("entry requote place failed signal=%s: %s", sid, exc)
                storage.append_risk_audit(
                    self.conn,
                    action="entry_requote_failed",
                    detail=f"signal={sid} reason={exc}",
                )
                continue
            exch_id = str(order.get("id") or "") if isinstance(order, dict) else None
            remember_order(
                self.conn,
                client_order_id=new_cid,
                exchange_order_id=exch_id,
                signal_id=sid,
                leg="entry",
                symbol=sym,
                side=side,
                status=str((order or {}).get("status") or "open")
                if isinstance(order, dict)
                else "open",
                qty=qty,
                filled=0.0,
                price=new_px,
            )
            storage.append_risk_audit(
                self.conn,
                action=p40.ENTRY_REQUOTE_AUDIT,
                detail=f"signal={sid} old={limit_px} new={new_px}",
            )
            events.append(("entry_requoted", sid))
        return events

    # -- late fills / risk book -------------------------------------------------------

    def _load_signal(self, signal_id: str) -> NormalizedSignal | None:
        raw = storage.latest_signal_payload(self.conn, signal_id)
        if not raw:
            return None
        try:
            return NormalizedSignal.model_validate_json(raw)
        except Exception as exc:  # noqa: BLE001 - corrupt payload: caller alerts
            logger.error("cannot load signal payload %s: %s", signal_id, exc)
            return None

    def protect_entry_fill(
        self, signal_id: str, symbol: str, total_filled: float, entry_avg: float
    ) -> dict[str, Any]:
        """Protect an entry that filled (or filled more) after it was placed.

        First fill: place SL + TPs for the filled size. Further fills: place a new
        SL for the full size FIRST, then cancel the old SL (never a gap), and add
        TPs for the newly filled part only.
        """
        self.sizer.book.mark_confirmed(signal_id)
        pos = storage.get_position(self.conn, signal_id)
        prev_qty = float(pos.get("qty") or 0.0) if storage.is_position_open(pos) else 0.0
        first_fill = prev_qty <= 0
        has_sl_row = any(
            o.get("signal_id") == signal_id and str(o.get("leg") or "").lower() == "sl"
            for o in storage.list_open_orders(self.conn)
        )
        repair_unprotected = (
            storage.is_position_open(pos)
            and prev_qty > 0
            and not bool((pos or {}).get("has_stop"))
            and not has_sl_row
            and total_filled >= prev_qty - 1e-12
            and total_filled > 0
        )
        if total_filled <= prev_qty + 1e-12 and not repair_unprotected:
            return {"ok": True, "reason": "no_new_fill"}
        if repair_unprotected:
            prev_qty = 0.0
        signal = self._load_signal(signal_id)
        side = (signal.side if signal else None) or (pos or {}).get("side")
        if signal is None or side not in ("long", "short"):
            storage.upsert_position(
                self.conn,
                signal_id=signal_id,
                symbol=symbol,
                side=side if side in ("long", "short") else None,
                qty=total_filled,
                entry_price=entry_avg,
                status="open",
                has_stop=bool((pos or {}).get("has_stop")) and prev_qty > 0,
            )
            self.emergency.trigger(
                EmergencyLevel.level_1,
                reason="unprotected_position",
                detail=f"{signal_id} late fill without signal data",
                trigger_key=f"unprotected:{signal_id}",
            )
            return {"ok": False, "reason": "no_signal_payload"}
        self._symbol_by_signal[signal_id] = symbol
        old_stops = [
            o
            for o in storage.list_open_orders(self.conn)
            if o.get("signal_id") == signal_id and str(o.get("leg") or "").lower() == "sl"
        ]
        stop = self._place_protective(signal, symbol, total_filled, entry_avg, place_tps=False)
        stop_ok = bool(stop.get("stop_ok"))
        if stop_ok and old_stops:
            self._cancel_order_rows(old_stops, symbol=symbol)
        delta = total_filled - prev_qty
        tps = self._place_protective(signal, symbol, delta, entry_avg, place_stop=False)
        has_stop = stop_ok or bool(old_stops)  # old stop still covers the earlier part
        storage.upsert_position(
            self.conn,
            signal_id=signal_id,
            symbol=symbol,
            side=signal.side,
            qty=total_filled,
            entry_price=entry_avg,
            status="open",
            has_stop=has_stop,
        )
        if stop_ok:
            record_event(self.conn, "PROTECTION_CONFIRMED", {"signal_id": signal_id})
        else:
            self.emergency.trigger(
                EmergencyLevel.level_1,
                reason="unprotected_position",
                detail=f"{signal_id} late-fill stop failed",
                trigger_key=f"unprotected:{signal_id}",
            )
        storage.append_risk_audit(
            self.conn,
            action="late_fill_protected" if stop_ok else "late_fill_stop_failed",
            detail=f"signal={signal_id} prev={prev_qty} filled={total_filled}",
        )
        if prev_qty <= 0:
            self._trade_alert_entry_filled(signal_id, symbol, signal.side, total_filled, entry_avg)
        if first_fill or total_filled > prev_qty + 1e-12:
            try:
                storage.mark_signal_filled(self.conn, signal_id)
                if first_fill:
                    record_event(
                        self.conn,
                        "ORDER_FILLED",
                        {
                            "signal_id": signal_id,
                            "event_type": "ORDER_FILLED",
                            "filled": total_filled,
                            "filled_at": datetime.now(UTC).isoformat(),
                            "fill_price": entry_avg,
                        },
                        execution_mode=self.config.mode.value,
                    )
            except Exception as exc:  # noqa: BLE001 - stop is already placed
                logger.warning("ORDER_FILLED feedback failed signal=%s: %s", signal_id, exc)
        return {"ok": stop_ok, "stop": stop, "tps": tps, "prev_qty": prev_qty}

    def on_tp_executed(
        self, signal_id: str, tp_index: int, *, filled_qty: float, position_qty_before: float
    ) -> dict[str, Any]:
        """A TP executed on the venue: shrink tracked risk; move the stop to breakeven
        ON THE VENUE when configured, and only then release the trade's risk."""
        self._reduce_risk_book(
            signal_id, closed_qty=filled_qty, position_qty_before=position_qty_before
        )
        pos = storage.get_position(self.conn, signal_id)
        sym = str((pos or {}).get("symbol") or self._symbol_by_signal.get(signal_id) or "")
        computed = max(0.0, position_qty_before - filled_qty)
        db_remaining = float((pos or {}).get("qty") or 0.0)
        remaining = min(db_remaining, computed) if db_remaining > 1e-12 else computed
        tp_price: float | None = None
        tp_cur = self.conn.execute(
            "SELECT price FROM orders WHERE signal_id = ? AND leg = ? "
            "ORDER BY updated_at DESC LIMIT 1",
            (signal_id, f"tp{tp_index}"),
        )
        tp_row = tp_cur.fetchone()
        if tp_row is not None and tp_row[0] is not None:
            tp_price = float(tp_row[0])
        alerts = self.trade_alerts
        if alerts is not None:
            try:
                alerts.tp_hit(
                    signal_id=signal_id,
                    symbol=sym,
                    tp_index=tp_index,
                    closed_qty=filled_qty,
                    remaining_qty=remaining,
                    price=tp_price,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("trade alert tp_hit failed signal=%s: %s", signal_id, exc)
        n = self.config.sl.move_to_breakeven_after_tp
        if n <= 0 or tp_index < n:
            return {"ok": True, "breakeven": False}
        if sym:
            remaining = self._effective_remaining_qty(signal_id, sym, db_qty=remaining)
            if remaining < self._min_lot_qty(sym) - 1e-9:
                self._close_signal_flat(signal_id, sym, reason=f"tp{tp_index}")
                return {"ok": True, "breakeven": False, "closed": True}
        pos = storage.get_position(self.conn, signal_id)
        if not storage.is_position_open(pos):
            return {"ok": True, "breakeven": False}
        assert pos is not None
        entry = float(pos.get("entry_price") or 0.0)
        side = str(pos.get("side") or "")
        if entry <= 0 or side not in ("long", "short"):
            return {"ok": False, "breakeven": False, "reason": "no_entry_price"}
        off = float(self.config.sl.be_offset_pct or 0.0) / 100.0
        be_price = entry * (1.0 + off) if side == "long" else entry * (1.0 - off)
        info = self._market_info(str(pos["symbol"]))
        snapped = snap_price_for_market(be_price, info, side=side, kind="stop")
        if snapped.ok and snapped.price is not None:
            be_price = snapped.price
        old_stops = [
            o
            for o in storage.list_open_orders(self.conn)
            if o.get("signal_id") == signal_id and str(o.get("leg") or "").lower() == "sl"
        ]
        ok = repair_stop_if_missing(
            self.conn,
            self.adapter,
            signal_id=signal_id,
            symbol=str(pos["symbol"]),
            side=side,
            qty=float(pos["qty"]),
            stop_price=float(be_price),
            info=info,
        )
        if not ok:
            # Old stop stays in force; risk is NOT released.
            storage.append_risk_audit(self.conn, action="breakeven_move_failed", detail=signal_id)
            return {"ok": False, "breakeven": False}
        self._cancel_order_rows(old_stops, symbol=str(pos["symbol"]))
        self.on_breakeven(signal_id)
        storage.append_risk_audit(
            self.conn, action="breakeven_moved", detail=f"signal={signal_id} stop={be_price}"
        )
        return {"ok": True, "breakeven": True, "stop": be_price}

    def shrink_book_to_fill(self, signal_id: str, filled: float) -> bool:
        """An entry ended with less than planned: only the filled part is at risk."""
        pos = self.sizer.book.get(signal_id)
        if pos is None or filled <= 0 or pos.initial_qty <= 0:
            return False
        if filled >= pos.initial_qty * (1 - 1e-9) or pos.remaining_qty < pos.initial_qty:
            return False
        pos.initial_risk_usdt = pos.initial_risk_usdt * (filled / pos.initial_qty)
        pos.initial_qty = filled
        pos.remaining_qty = filled
        return True

    def _persist_decision_snapshot(
        self,
        signal: NormalizedSignal,
        *,
        sizing: SizingResult | None,
        equity: float | None,
        outcome: str,
        reason: str | None,
        rejection_stage: str | None,
    ) -> None:
        import json
        import uuid

        cap_pct = self._binding_portfolio_cap_pct()
        snap = self.sizer.book.snapshot(equity=float(equity or 0.0), max_total_pct=cap_pct)
        contributors = {
            "open": snap.confirmed_open_risk_usdt,
            "pending": snap.pending_risk_usdt,
            "in_flight": snap.in_flight_usdt,
            "signal_ids": sorted(self.sizer.book.signal_ids()),
        }
        try:
            storage.insert_decision_snapshot(
                self.conn,
                correlation_id=uuid.uuid4().hex,
                signal_id=signal.id,
                symbol=signal.symbol,
                side=signal.side,
                mode=self.config.mode.value,
                outcome=outcome,
                reason=reason,
                rejection_stage=rejection_stage,
                policy_version=int(getattr(self.config.risk, "config_version", 1) or 1),
                cap_source="max_portfolio_risk_pct"
                if self.config.risk.max_portfolio_risk_pct
                <= self.sizer.settings.max_total_open_risk_pct
                else "SIGNALPILOT_MAX_TOTAL_OPEN_RISK_PCT",
                equity_usdt=equity,
                cap_pct=cap_pct,
                budget_usdt=snap.budget_usdt,
                open_risk_usdt=snap.confirmed_open_risk_usdt,
                pending_risk_usdt=snap.pending_risk_usdt + snap.in_flight_usdt,
                remaining_usdt=getattr(sizing, "remaining_usdt", None) or snap.available_usdt,
                requested_risk_usdt=getattr(sizing, "requested_risk_usdt", None)
                or getattr(sizing, "risk_usdt", None),
                shortfall_usdt=getattr(sizing, "shortfall_usdt", None),
                qty_before_rounding=getattr(sizing, "qty_before_rounding", None),
                qty_after_rounding=getattr(sizing, "qty_after_rounding", None)
                or getattr(sizing, "quantity", None),
                state_freshness="ok" if equity and equity > 0 else "unverified",
                contributors_json=json.dumps(contributors, separators=(",", ":")),
            )
        except Exception:
            logger.exception("decision snapshot write failed")

    def _live_risk_signal_ids(self) -> set[str]:
        live: set[str] = set()
        for pos in storage.list_open_positions(self.conn):
            sid = str(pos.get("signal_id") or "")
            if sid and storage.is_position_open(pos):
                live.add(sid)
        orders = (
            storage.list_open_orders(self.conn)
            if self.conn is None
            else storage.list_inflight_orders(self.conn)
        )
        for order in orders:
            sid = str(order.get("signal_id") or "")
            if not sid:
                continue
            leg = str(order.get("leg") or "").lower()
            status = str(order.get("status") or "").lower()
            if leg.startswith("entry") or status in {"unknown", "submitting"}:
                live.add(sid)
        return live

    def prune_stale_risk_reservations(self) -> list[str]:
        """Release book rows not backed by a position, open order, or unknown submission."""
        live = (
            self._live_risk_signal_ids()
            if hasattr(self, "_live_risk_signal_ids")
            else ExecutionManager._live_risk_signal_ids(self)
        )
        return self.sizer.book.prune_stale(live)

    def rehydrate_risk_book(self) -> int:
        """Rebuild the in-memory open-risk book from SQLite after a restart.

        Linear base units: adverse price is max(0, entry-stop) long / max(0, stop-entry)
        short. Modeled costs and unprotected exposure are reserved separately.
        Missing protection or stale price never credits 0 risk.
        """
        from signalpilot.risk.limits import OpenPosition

        added = 0
        blocked = False
        block_reason = None
        # Offline probes mock list_open_orders and pass conn=None; live rehydrate
        # still includes submitting/unknown rows via list_inflight_orders.
        if self.conn is None:
            orders = storage.list_open_orders(self.conn)
        else:
            orders = storage.list_inflight_orders(self.conn)
        # Dedupe by exchange id (fallback client id); keep the highest cumulative fill.
        by_ex: dict[str, dict[str, Any]] = {}
        for o in orders:
            key = str(o.get("exchange_order_id") or o.get("client_order_id") or "")
            if not key:
                continue
            prev = by_ex.get(key)
            if prev is None or float(o.get("filled") or 0.0) >= float(prev.get("filled") or 0.0):
                by_ex[key] = o
        orders = list(by_ex.values())

        stops: dict[str, dict[str, Any]] = {}
        pending_entry_qty: dict[str, float] = {}
        pending_entry_px: dict[str, float] = {}
        pending_symbol: dict[str, str] = {}
        inflight_ids: set[str] = set()
        for o in orders:
            sid = str(o.get("signal_id") or "")
            if not sid:
                continue
            leg = str(o.get("leg") or "").lower()
            status = str(o.get("status") or "").lower()
            if status in {"unknown", "submitting"}:
                inflight_ids.add(sid)
            if leg in {"sl", "stop", "stop_loss"}:
                stops[sid] = o
            if leg.startswith("entry"):
                qty = float(o.get("qty") or 0.0)
                filled = float(o.get("filled") or 0.0)
                remain = max(0.0, qty - filled)
                pending_entry_qty[sid] = pending_entry_qty.get(sid, 0.0) + remain
                if o.get("price"):
                    pending_entry_px[sid] = float(o["price"])
                if o.get("symbol"):
                    pending_symbol[sid] = str(o["symbol"])

        positions = {
            str(p["signal_id"]): p
            for p in storage.list_open_positions(self.conn)
            if storage.is_position_open(p)
        }
        sids = set(positions) | set(pending_entry_qty) | inflight_ids
        settings = getattr(self.sizer, "settings", None)
        fee = float(getattr(settings, "round_trip_cost_pct", 0.0) or 0.0) / 100.0

        for sid in sids:
            if not sid or sid in self.sizer.book:
                continue
            signal = self._load_signal(sid)
            pos = positions.get(sid)
            filled_qty = float(pos["qty"]) if pos else 0.0
            residual = float(pending_entry_qty.get(sid) or 0.0)
            qty = filled_qty + residual
            if qty <= 0 and sid in inflight_ids:
                qty = float(pending_entry_qty.get(sid) or 0.0) or 1e-12
            if qty <= 0:
                continue
            side = str((pos or {}).get("side") or (signal.side if signal else "") or "")
            entry = None
            if pos and pos.get("entry_price"):
                entry = float(pos["entry_price"])
            elif sid in pending_entry_px:
                entry = pending_entry_px[sid]
            elif signal is not None and signal.entry:
                entry = float(signal.entry)
            sl_row = stops.get(sid)
            sl = float(sl_row["price"]) if sl_row and sl_row.get("price") else None
            if sl is None and signal is not None:
                sl = signal.initial_sl if signal.initial_sl is not None else signal.sl
            acked = bool(sl_row and sl_row.get("exchange_order_id"))
            stop_qty = float(sl_row.get("qty") or 0.0) if sl_row else 0.0
            has_stop_flag = bool(pos and pos.get("has_stop"))
            stale_price = entry is None or not math.isfinite(entry) or entry <= 0
            wrong_side = False
            if sl is not None and entry and side in {"long", "short"}:
                if side == "long" and sl >= entry:
                    # BE is allowed only when confirmed; otherwise treat as unprotected credit.
                    if abs(sl - entry) <= 1e-12 and acked and has_stop_flag:
                        pass
                    elif sl > entry:
                        wrong_side = True
                if side == "short" and sl <= entry:
                    if abs(sl - entry) <= 1e-12 and acked and has_stop_flag:
                        pass
                    elif sl < entry:
                        wrong_side = True
            confirmed_be = (
                sl is not None
                and entry
                and abs(float(sl) - float(entry)) <= 1e-9
                and acked
                and has_stop_flag
                and (stop_qty <= 0 or abs(stop_qty - filled_qty) <= 1e-6 or filled_qty <= 0)
            )
            missing_protection = filled_qty > 0 and (
                sl is None or not acked or wrong_side or not has_stop_flag
            )
            if confirmed_be:
                adverse = 0.0
            elif sl is not None and entry and not stale_price and not wrong_side:
                if side == "short":
                    adverse = max(0.0, float(sl) - float(entry))
                else:
                    adverse = max(0.0, float(entry) - float(sl))
            else:
                adverse = 0.0
            cost = (float(entry) * qty * fee) if entry and not stale_price else 0.0
            price_risk = adverse * qty
            risk = price_risk + cost
            if missing_protection or stale_price or (sl is None and filled_qty > 0):
                # Conservative: full remaining notional, never 0.
                conservative = (float(entry) * qty) if entry and entry > 0 else max(qty, 1.0)
                risk = max(risk, conservative)
                blocked = True
                block_reason = "missing_protection" if missing_protection else "stale_price"
            if risk <= 0:
                risk = max((float(entry) * qty) if entry else qty, 1e-9)
            kind = (
                "confirmed"
                if filled_qty > 0
                else ("in_flight" if sid in inflight_ids else "pending")
            )
            self.sizer.book.add(
                OpenPosition(
                    signal_id=sid,
                    strategy_id=signal.strategy_id if signal else None,
                    initial_qty=qty,
                    remaining_qty=qty,
                    initial_risk_usdt=risk,
                    kind=kind,
                    breakeven=False,
                )
            )
            sym = (pos or {}).get("symbol") or pending_symbol.get(sid)
            if sym:
                self._symbol_by_signal.setdefault(sid, str(sym))
            self._strategy_by_signal.setdefault(
                sid, signal.strategy_id if signal is not None else None
            )
            added += 1
        self.sizer.book.block_new_entries = blocked
        self.sizer.book.block_reason = block_reason
        if blocked:
            logger.error("risk rehydrate blocked new entries reason=%s", block_reason)
            alerts = getattr(self, "trade_alerts", None)
            if alerts is not None:
                try:
                    alerts.alert("unprotected_exposure", "risk_book", str(block_reason))
                except Exception:
                    logger.warning("unprotected exposure alert failed")
        ExecutionManager.prune_stale_risk_reservations(self)
        if added:
            logger.info(
                "risk book rehydrated: %d trade(s), open risk %.4f USDT",
                added,
                self.sizer.book.total_open_risk_usdt(),
            )
        return added

    def run_leftover_hygiene(self) -> int:
        from signalpilot.execution.leftover_hygiene import cleanup_leftover_protective_orders

        try:
            return cleanup_leftover_protective_orders(self.conn)
        except Exception:
            logger.exception("leftover protective hygiene failed")
            return 0

    def _place_protective(
        self,
        signal: NormalizedSignal,
        symbol: str,
        qty: float,
        entry_avg: float,
        *,
        place_stop: bool = True,
        place_tps: bool = True,
    ) -> dict[str, Any]:
        from signalpilot.execution.protective_plan import plan_protective_orders

        out: dict[str, Any] = {"stop_ok": False, "tps": []}
        if signal.side not in ("long", "short"):
            return out
        close_side: OrderSide = "sell" if signal.side == "long" else "buy"
        stop = signal.initial_sl if signal.initial_sl is not None else signal.sl
        reduce_only = self.config.exchange.market_type == "usdt_swap"

        live_like = self.config.mode.value not in {"paper", "shadow", "backtest"}
        info = self._market_info(symbol, required=live_like)
        from signalpilot.execution.tp_plan import resolve_tp_prices_and_split

        tp_prices, tp_split, tp_custom, tp_plan = resolve_tp_prices_and_split(
            signal,
            tp_split=self.config.tp.split,
            tp_custom=self.config.tp.custom_portions,
        )
        plan = plan_protective_orders(
            side=signal.side,
            position_qty=qty,
            entry_avg=entry_avg,
            stop_raw=float(stop) if stop is not None else None,
            tp_prices=tp_prices,
            info=info,
            tp_split=tp_split,
            tp_custom=tp_custom,
            stop_cover_full=reduce_only,
        )
        out["tp_plan_mode"] = tp_plan.mode
        out["tp_plan_single_full"] = tp_plan.single_full_tp
        if not place_stop:
            plan = dataclasses.replace(plan, stop=None, stop_reject=None)
        if not place_tps:
            plan = dataclasses.replace(plan, take_profits=[], tp_reject=None)
        if plan.stop_reject:
            out["stop_error"] = plan.stop_reject
        if plan.tp_reject:
            out.setdefault("tp_errors", []).append(plan.tp_reject)

        if plan.stop is not None:
            stop_qty = plan.stop.qty
            stop_px = plan.stop.price
            cid = next_client_order_id(self.conn, signal.id, "sl")
            try:
                order = self.adapter.place_protective_stop(
                    symbol,
                    close_side,
                    stop_qty,
                    stop_px,
                    client_order_id=cid,
                    reduce_only=reduce_only,
                )
                remember_order(
                    self.conn,
                    client_order_id=cid,
                    exchange_order_id=str(order.get("id")) if order.get("id") else None,
                    signal_id=signal.id,
                    leg="sl",
                    symbol=symbol,
                    side=close_side,
                    status=str(order.get("status")),
                    qty=stop_qty,
                    price=stop_px,
                )
                confirmed = self._stop_exchange_confirmed(
                    cid, symbol=symbol, placement=order if isinstance(order, dict) else None
                )
                out["stop"] = order
                out["exchange_confirmed"] = confirmed
                out["stop_ok"] = confirmed
                if not confirmed:
                    out["stop_error"] = "sl_unconfirmed"
            except Exception as exc:
                logger.error("SL placement failed signal=%s: %s", signal.id, exc)
                out["stop_error"] = str(exc)
                from signalpilot.exchange.venue_error import parse_from_exception

                vinfo = parse_from_exception(exc)
                self._record_order_event(
                    intent="place",
                    outcome="failure",
                    signal_id=signal.id,
                    symbol=symbol,
                    side=close_side,
                    leg="sl",
                    client_order_id=cid,
                    qty=stop_qty,
                    price=stop_px,
                    venue_code=vinfo.official_code,
                    venue_message=vinfo.message,
                    request_id=vinfo.request_id,
                    http_status=vinfo.http_status,
                    detail=vinfo.safe_text,
                )

        for tp_plan in plan.take_profits:
            cid = next_client_order_id(self.conn, signal.id, f"tp{tp_plan.leg_index}")
            tp_qty = tp_plan.qty
            tp_price = tp_plan.price
            try:
                order = self.adapter.place_take_profit(
                    symbol,
                    close_side,
                    tp_qty,
                    tp_price,
                    client_order_id=cid,
                    reduce_only=reduce_only,
                )
                remember_order(
                    self.conn,
                    client_order_id=cid,
                    exchange_order_id=str(order.get("id")) if order.get("id") else None,
                    signal_id=signal.id,
                    leg=f"tp{tp_plan.leg_index}",
                    symbol=symbol,
                    side=close_side,
                    status=str(order.get("status")),
                    qty=tp_qty,
                    price=tp_price,
                )
                out["tps"].append(order)
            except Exception as exc:
                logger.error(
                    "TP%d placement failed signal=%s: %s", tp_plan.leg_index, signal.id, exc
                )
                out.setdefault("tp_errors", []).append(str(exc))
                from signalpilot.exchange.venue_error import parse_from_exception

                vinfo = parse_from_exception(exc)
                self._record_order_event(
                    intent="place",
                    outcome="failure",
                    signal_id=signal.id,
                    symbol=symbol,
                    side=close_side,
                    leg=f"tp{tp_plan.leg_index}",
                    client_order_id=cid,
                    qty=tp_qty,
                    price=tp_price,
                    venue_code=vinfo.official_code,
                    venue_message=vinfo.message,
                    request_id=vinfo.request_id,
                    http_status=vinfo.http_status,
                    detail=vinfo.safe_text,
                )
        return out

    def _occupied_signal_ids(self) -> set[str]:
        ids = set(self.sizer.book.signal_ids())
        ids.update(self._symbol_by_signal.keys())
        for pos in storage.list_open_positions(self.conn):
            sid = str(pos.get("signal_id") or "")
            if sid:
                ids.add(sid)
        for order in storage.list_inflight_orders(self.conn):
            leg = str(order.get("leg") or "").lower()
            if leg != "entry" and not leg.startswith("entry"):
                continue
            sid = str(order.get("signal_id") or "")
            if sid:
                ids.add(sid)
        return ids

    def _entry_occupancy(self) -> tuple[set[str], dict[str, int]]:
        ids = self._occupied_signal_ids()
        symbol_by_id: dict[str, str] = dict(self._symbol_by_signal)
        for pos in storage.list_open_positions(self.conn):
            sid = str(pos.get("signal_id") or "")
            sym = signal_to_ccxt_symbol(str(pos.get("symbol") or "")) or str(
                pos.get("symbol") or ""
            )
            if sid and sym:
                symbol_by_id.setdefault(sid, sym)
        for order in storage.list_open_orders(self.conn):
            leg = str(order.get("leg") or "").lower()
            if leg != "entry" and not leg.startswith("entry"):
                continue
            sid = str(order.get("signal_id") or "")
            sym = signal_to_ccxt_symbol(str(order.get("symbol") or "")) or str(
                order.get("symbol") or ""
            )
            if sid and sym:
                symbol_by_id.setdefault(sid, sym)
        counts: dict[str, int] = {}
        for sid in ids:
            sym = symbol_by_id.get(sid)
            if not sym:
                continue
            counts[sym] = counts.get(sym, 0) + 1
        return ids, counts

    def _near_entry_grace_seconds(self) -> int:
        if str(self.config.entry.type).lower() == "limit":
            unfilled = int(getattr(self.config.entry, "unfilled_timeout_seconds", 0) or 0)
            if unfilled > 0:
                return max(FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS, unfilled)
        return FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS

    def _near_entry_block_reason(
        self,
        signal: NormalizedSignal,
        symbol: str,
        *,
        follow: bool,
        limit_at_signal: bool = False,
    ) -> str | None:
        if not follow:
            if self._entry_price_allowed(signal, symbol):
                return None
            return "price_outside_entry_zone"
        try:
            last = float(self.adapter.fetch_ticker(symbol).get("last") or 0.0)
            if limit_at_signal or str(self.config.entry.type).lower() == "limit":
                ok, reason = limit_rest_entry_allowed(signal, last)
            else:
                ok, reason = price_is_near_entry(
                    signal,
                    last,
                    max_slippage_pct=self.config.entry.max_slippage_pct,
                    max_adverse_r=self.config.entry.max_adverse_r,
                )
        except Exception:
            ok, reason = False, "entry_price_unavailable"
        if ok:
            return None
        return near_entry_skip_reason(
            reason or "price_not_near_entry",
            age_seconds=signal_age_seconds(signal),
            grace_seconds=self._near_entry_grace_seconds(),
        )

    def _apply_free_margin_fit(
        self,
        sizing: SizingResult,
        *,
        limits: MarketLimits | None,
        signal_id: str,
    ) -> tuple[str | None, SizingResult]:
        needed = sizing.margin_usdt
        if needed is None:
            return None, sizing
        fetch_avail = getattr(self.adapter, "fetch_available_quote", None)
        if not callable(fetch_avail):
            return None, sizing
        try:
            free = float(fetch_avail("USDT"))
        except Exception:
            return "free_margin_unavailable", sizing
        from signalpilot.risk.margin_fit import fit_sizing_to_free_margin

        fitted, reason = fit_sizing_to_free_margin(sizing, free_usdt=free, limits=limits)
        if reason:
            return reason, sizing
        if fitted is None:
            return None, sizing
        if (
            fitted.quantity is not None
            and sizing.quantity is not None
            and fitted.risk_usdt is not None
            and abs(fitted.quantity - sizing.quantity) > 1e-12
        ):
            pos = self.sizer.book.get(signal_id)
            if pos is not None:
                pos.initial_qty = fitted.quantity
                pos.remaining_qty = fitted.quantity
                pos.initial_risk_usdt = fitted.risk_usdt
        return None, fitted

    def _entry_price_allowed(self, signal: NormalizedSignal, symbol: str) -> bool:
        zone = signal.entry_zone
        if zone is None:
            return True
        try:
            last = float(self.adapter.fetch_ticker(symbol).get("last") or 0.0)
        except Exception:
            return True
        if last <= 0:
            return True
        ok, _reason = price_is_near_entry(
            signal,
            last,
            max_slippage_pct=self.config.entry.max_slippage_pct,
            max_adverse_r=self.config.entry.max_adverse_r,
        )
        return ok

    def _live_entry_ref(self, signal: NormalizedSignal, symbol: str) -> float | None:
        """Prefer live last for sizing/limit so risk_pct matches the fill price."""
        try:
            last = float(self.adapter.fetch_ticker(symbol).get("last") or 0.0)
        except Exception:
            last = 0.0
        if last > 0:
            return last
        return self._entry_ref(signal)

    def _entry_ref(self, signal: NormalizedSignal) -> float | None:
        if signal.entry is not None:
            return float(signal.entry)
        if signal.entry_zone is not None:
            if signal.side == "long":
                return float(signal.entry_zone.low)
            if signal.side == "short":
                return float(signal.entry_zone.high)
            return (signal.entry_zone.low + signal.entry_zone.high) / 2.0
        if signal.entries:
            return float(signal.entries[0])
        return None

    def refresh_markets_cache(self, *, force: bool = False) -> int:
        """Refresh stored increments from the connected exchange."""
        venue = str(self.config.exchange.name)
        market_type = str(self.config.exchange.market_type)
        return self.markets_cache.refresh_from_adapter(
            self.adapter, venue=venue, market_type=market_type, force_reload=force
        )

    def _market_info(self, symbol: str, *, required: bool = False) -> Any:
        venue = str(self.config.exchange.name)
        market_type = str(self.config.exchange.market_type)

        def _loader() -> dict:
            if hasattr(self.adapter, "_markets") and required:
                # Force a live reload when the cache cannot satisfy this symbol.
                try:
                    current = getattr(self.adapter, "_markets", None)
                    if isinstance(current, dict) and symbol not in current:
                        self.adapter._markets = {}
                except Exception:
                    pass
            return self.adapter.load_markets() or {}

        rec = self.markets_cache.ensure_market(
            venue=venue,
            market_type=market_type,
            symbol=symbol,
            loader=_loader,
        )
        if rec is not None:
            return rec.to_market_info()
        try:
            markets = self.adapter.load_markets() or {}
        except Exception:
            markets = {}
        info = markets.get(symbol) if isinstance(markets, dict) else None
        if info is not None:
            self.markets_cache.put_from_info(
                venue=venue,
                market_type=market_type,
                info=info,
                source=f"{venue}.{market_type}.load_markets",
            )
            try:
                self.markets_cache.save()
            except Exception as exc:
                logger.warning("markets cache save failed: %s", exc)
        return info

    def _limits_for(self, symbol: str) -> MarketLimits:
        info = self._market_info(symbol, required=False)
        if info is None:
            return MarketLimits()
        return MarketLimits(
            min_amount=float(getattr(info, "min_amount", 0) or 0),
            min_cost=float(getattr(info, "min_cost", 0) or 0),
            amount_step=getattr(info, "amount_step", None),
            amount_increment=getattr(info, "amount_increment", None),
        )
