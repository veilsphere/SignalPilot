"""Execution manager: signal → orders → protective legs (paper + live adapters)."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any, Literal

from decimal import Decimal

from signalpilot.config import AppConfig, ProcessState
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.execution.adapter_lock import adapter_order_lock
from signalpilot.execution.entry_reasons import is_transient_entry_reason
from signalpilot.execution.follow_api import (
    follow_api_enabled,
    is_binding_emergency_reason,
)
from signalpilot.execution.near_entry import (
    FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS,
    is_stop_or_tp_leg,
    near_entry_skip_reason,
    price_is_near_entry,
    signal_age_seconds,
)
from signalpilot.execution.guardian import audit_protection, repair_stop_if_missing
from signalpilot.execution.guardian import reconcile_fill_vs_protection
from signalpilot.execution.idempotency import find_existing, make_client_order_id, remember_order
from signalpilot.execution.states import OrderState, PositionState
from signalpilot.execution.transition import transition_position
from signalpilot.execution.transition import transition_order
from signalpilot.execution.unknown_guard import blocks_new_entry
from signalpilot.execution.venue_reject import is_definite_venue_reject
from signalpilot.exchange.markets_cache import MarketsCache
from signalpilot.exchange.precision import snap_amount_for_market, snap_price_for_market
from signalpilot.feedback.mtb import record_event
from signalpilot.regime.consumer import MarketRegimeConsumer
from signalpilot.risk.limits import RiskGuard
from signalpilot.risk.sizing import MarketLimits, PositionSizer, SizingResult, floor_to_step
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
        self.sizer = PositionSizer(config=config.sizing, leverage=config.leverage)
        self.risk_guard = risk_guard or RiskGuard(conn, config.risk)
        self.emergency = EmergencyEngine(conn)
        self.regime = MarketRegimeConsumer(conn)
        self.reconciled = not config.recovery.block_entries_until_reconciled
        self._symbol_by_signal: dict[str, str] = {}
        data_dir = getattr(config, "data_dir", None)
        self.markets_cache = MarketsCache.for_data_dir(data_dir) if data_dir is not None else MarketsCache(
            Path("data") / "markets-cache.json"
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

    def mark_reconciled(self) -> None:
        self.reconciled = True
        from signalpilot.operator_audit import append_operator_audit

        append_operator_audit(
            self.conn,
            action="reconcile_complete",
            category="system",
            actor="system",
            source="worker",
            detail="startup reconcile finished; new entries may proceed",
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
    ) -> SizingResult:
        return self.sizer.plan_entry(
            signal,
            equity=equity,
            limits=limits,
            follow_api=self._follow_api(),
            max_portfolio_risk_pct=self.config.risk.max_portfolio_risk_pct,
        )

    def on_breakeven(self, signal_id: str) -> bool:
        return self.sizer.mark_breakeven(signal_id)

    def on_closed(self, signal_id: str) -> None:
        self.sizer.close(signal_id)
        storage.mark_signal_protective_orders_closed(self.conn, signal_id)

    def handle_signal_opened(self, signal: NormalizedSignal) -> dict[str, Any]:
        """Size and place entry (+ protective legs after fill). No-op unless running."""
        result = self._execute_signal_opened(signal)
        self._finalize_entry_attempt(signal, result)
        return result

    def _finalize_entry_attempt(self, signal: NormalizedSignal, result: dict[str, Any]) -> None:
        """Settle the durable queue and remember a permanent reject.

        Transient blocks (process state, reconcile, emergency, exchange errors)
        stay pending so a later poll can retry and keep the real reason instead
        of looking like too_old. Successful retries clear a previous skip.
        """
        ok = bool(result.get("ok"))
        if ok:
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
        # Place/cancel/close failures are recorded at the adapter call site.
        # Other blocks (near-entry, risk, sizing, process state) are skips here.
        if reason_text and not reason_text.startswith("create_order:"):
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
                if existing is not None and existing.raw_hash:
                    storage.upsert_processed(
                        self.conn,
                        signal_id=signal.id,
                        status=existing.last_status,
                        raw_hash=existing.raw_hash,
                        skip_reason=reason_text,
                    )
            return
        storage.complete_queue_for_signal(self.conn, signal.id, status="rejected")
        if not reason_text:
            return
        existing = storage.get_processed(self.conn, signal.id)
        if existing is None or not existing.raw_hash:
            return
        storage.upsert_processed(
            self.conn,
            signal_id=signal.id,
            status=existing.last_status,
            raw_hash=existing.raw_hash,
            skip_reason=reason_text,
        )

    def _follow_api(self) -> bool:
        return follow_api_enabled(self.config)

    def _execute_signal_opened(self, signal: NormalizedSignal) -> dict[str, Any]:
        if self.state != ProcessState.running:
            return {"ok": False, "reason": f"process_{self.state.value}"}
        if self.config.mode.value != "paper" and self.state != ProcessState.running:
            return {"ok": False, "reason": "not_running"}
        follow = self._follow_api()
        if not self.reconciled and not follow:
            return {"ok": False, "reason": "awaiting_reconcile"}
        if not self.emergency.allows_new_entries():
            if not follow or is_binding_emergency_reason(self.emergency.reason):
                return {"ok": False, "reason": "emergency_block"}
        if not follow and not self.regime.allows_new_entries():
            return {"ok": False, "reason": "regime_block"}

        blocked, unk_reason = blocks_new_entry(
            self.conn, signal_id=signal.id, freeze_others=not follow
        )
        if blocked:
            return {"ok": False, "reason": unk_reason}

        symbol = signal_to_ccxt_symbol(signal.symbol)
        if not symbol:
            return {"ok": False, "reason": "no_symbol"}
        if signal.side not in ("long", "short"):
            return {"ok": False, "reason": "unknown_side"}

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

        near_reason = self._near_entry_block_reason(signal, symbol, follow=follow)
        if near_reason:
            return {"ok": False, "reason": near_reason}

        occupied_ids, symbol_counts = self._entry_occupancy()
        equity_pre = float(self.adapter.fetch_balance_quote("USDT"))
        ok, reason = self.risk_guard.can_open_new(
            open_positions=len(occupied_ids),
            book=self.sizer.book,
            equity=equity_pre,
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
        self.risk_guard.observe_equity(equity)

        limits = self._limits_for(symbol)
        entry_ref = self._entry_ref(signal)
        sizing = self.plan_entry(signal, equity=equity, limits=limits)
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
            sizing = SizingResult(**{**sizing.__dict__, "quantity": snapped.amount})

        margin_block = self._insufficient_free_margin(sizing)
        if margin_block:
            self.sizer.close(signal.id)
            logger.warning("entry blocked signal=%s reason=%s", signal.id, margin_block)
            record_event(self.conn, "RISK_REJECTED", {"signal_id": signal.id, "reason": margin_block})
            return {"ok": False, "reason": margin_block, "sizing": sizing}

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
        price = entry_ref if order_type == "limit" else None
        if price is not None and info is not None:
            if live_like and not (getattr(info, "price_increment", None) or getattr(info, "price_step", None)):
                self.sizer.close(signal.id)
                return {"ok": False, "reason": "missing_market_increment"}
            px = snap_price_for_market(float(price), info, side=signal.side, kind="limit_entry")
            if not px.ok or px.price is None:
                self.sizer.close(signal.id)
                return {"ok": False, "reason": px.reject_reason or "invalid_price"}
            price = px.price
        params = {"signal_price": entry_ref} if entry_ref is not None else {}

        try:
            if self.config.leverage != 1 or self.config.exchange.market_type == "usdt_swap":
                self.adapter.set_leverage_and_margin(
                    symbol, self.config.leverage, self.config.margin_mode
                )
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
                self.sizer.close(signal.id)
                from signalpilot.exchange.venue_error import parse_from_exception

                info = parse_from_exception(exc)
                self._record_order_event(
                    intent="place",
                    outcome="rejected" if definite else "failure",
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
                return {"ok": False, "reason": f"create_order:{exc}"}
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
        record_event(self.conn, "ORDER_SUBMITTED", {"signal_id": signal.id, "client_order_id": client_id})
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
            if protect.get("stop_ok"):
                record_event(self.conn, "PROTECTION_CONFIRMED", {"signal_id": signal.id})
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
                to_state=OrderState.filled
                if status == "closed"
                else OrderState.acknowledged,
            )
        return result

    def handle_tp_fill(self, signal: NormalizedSignal, tp_index: int) -> dict[str, Any]:
        """After TP N fills: optionally move SL to breakeven."""
        n = self.config.sl.move_to_breakeven_after_tp
        if n > 0 and tp_index + 1 >= n:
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
        self.sizer.partial_close(signal.id, reduce_pct / 100.0)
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
        return {"ok": True, "reduced_qty": reduce_qty, "remaining_qty": new_qty}

    def handle_move_stop(self, signal: NormalizedSignal) -> dict[str, Any]:
        """Cancel/replace SL at ``signal.sl`` when position exists."""
        if signal.sl is None:
            return {"ok": False, "reason": "no_sl_price"}
        symbol = self._symbol_by_signal.get(signal.id) or signal_to_ccxt_symbol(signal.symbol)
        if not symbol:
            return {"ok": False, "reason": "no_symbol"}
        pos = storage.get_position(self.conn, signal.id)
        if not pos or float(pos.get("qty") or 0) <= 0:
            return {"ok": False, "reason": "no_position"}
        qty = float(pos["qty"])
        side = pos.get("side") or signal.side
        for order in storage.list_open_orders(self.conn):
            if order.get("signal_id") == signal.id and str(order.get("leg") or "").lower() == "sl":
                try:
                    self.adapter.cancel_order(
                        str(order.get("exchange_order_id") or ""),
                        symbol,
                        client_order_id=order.get("client_order_id"),
                        stop=True,
                    )
                except Exception as exc:
                    logger.warning("move_stop cancel old SL %s: %s", order.get("client_order_id"), exc)
        ok = repair_stop_if_missing(
            self.conn,
            self.adapter,
            signal_id=signal.id,
            symbol=symbol,
            side=str(side),
            qty=qty,
            stop_price=float(signal.sl),
        )
        if not ok:
            self.emergency.trigger(
                EmergencyLevel.level_1,
                reason="move_stop_failed",
                detail=signal.id,
                trigger_key=f"move_stop_failed:{signal.id}",
            )
            return {"ok": False, "reason": "sl_placement_failed"}
        storage.append_risk_audit(self.conn, action="move_stop", detail=signal.id)
        return {"ok": True, "stop": float(signal.sl)}

    def _cancel_signal_orders(self, signal_id: str) -> dict[str, float]:
        """Cancel open legs; capture fills that race with cancel (§19.27)."""
        captured: dict[str, float] = {"entry_filled": 0.0}
        for order in storage.list_open_orders(self.conn):
            if order.get("signal_id") != signal_id:
                continue
            cid = str(order["client_order_id"])
            sym = order.get("symbol")
            leg = str(order.get("leg") or "").lower()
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
            remember_order(
                self.conn,
                client_order_id=cid,
                exchange_order_id=order.get("exchange_order_id"),
                signal_id=order.get("signal_id"),
                leg=order.get("leg") or "",
                symbol=sym,
                side=order.get("side"),
                status=after_status,
                qty=order.get("qty"),
                filled=after_filled,
                price=order.get("price"),
            )
            if leg == "entry":
                captured["entry_filled"] = max(captured["entry_filled"], after_filled)
        return captured

    def handle_site_close(
        self, signal: NormalizedSignal, *, inferred: bool = False, force: bool = False
    ) -> dict[str, Any]:
        if not force and not self.config.exits.honor_site_close and not self._follow_api():
            return {"ok": False, "reason": "honor_site_close_false"}
        symbol = self._symbol_by_signal.get(signal.id) or signal_to_ccxt_symbol(signal.symbol)
        if not symbol:
            self.on_closed(signal.id)
            return {"ok": True, "reason": "no_local_symbol"}

        captured = self._cancel_signal_orders(signal.id)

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
            cid = make_client_order_id(signal.id, "close", 0)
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
                return {"ok": False, "reason": str(exc), "inferred": inferred}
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
        return {"ok": True, "inferred": inferred}

    def _place_protective(
        self,
        signal: NormalizedSignal,
        symbol: str,
        qty: float,
        entry_avg: float,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {"stop_ok": False, "tps": []}
        if signal.side not in ("long", "short"):
            return out
        close_side: OrderSide = "sell" if signal.side == "long" else "buy"
        stop = signal.initial_sl if signal.initial_sl is not None else signal.sl
        reduce_only = self.config.exchange.market_type == "usdt_swap"

        live_like = self.config.mode.value not in {"paper", "shadow", "backtest"}
        info = self._market_info(symbol, required=live_like)
        stop_qty = qty
        if info is not None:
            qsnap = snap_amount_for_market(qty, info)
            if qsnap.ok and qsnap.amount is not None:
                stop_qty = qsnap.amount
        if stop is not None:
            stop_px = float(stop)
            if info is not None:
                psnap = snap_price_for_market(stop_px, info, side=signal.side, kind="stop")
                if psnap.ok and psnap.price is not None:
                    stop_px = psnap.price
            cid = make_client_order_id(signal.id, "sl", 0)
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
                out["stop_ok"] = True
                out["stop"] = order
            except Exception as exc:
                logger.error("SL placement failed signal=%s: %s", signal.id, exc)
                out["stop_error"] = str(exc)
                from signalpilot.exchange.venue_error import parse_from_exception

                err_info = parse_from_exception(exc)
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
                    venue_code=err_info.official_code,
                    venue_message=err_info.message,
                    request_id=err_info.request_id,
                    http_status=err_info.http_status,
                    detail=err_info.safe_text,
                )

        portions = _tp_portions(
            len(signal.tps), self.config.tp.split, self.config.tp.custom_portions
        )
        remaining = qty
        placed_any = False
        tps_list = list(signal.tps)
        portions_list = list(portions)
        n_legs = min(len(tps_list), len(portions_list)) if portions_list else 0
        for i in range(n_legs):
            tp = tps_list[i]
            portion = portions_list[i]
            if i < n_legs - 1:
                slice_qty = qty * portion
            else:
                slice_qty = remaining
            if slice_qty <= 0:
                continue
            if info is not None:
                tsnap = snap_amount_for_market(slice_qty, info)
                if not tsnap.ok or tsnap.amount is None or tsnap.amount <= 0:
                    continue
                slice_qty = tsnap.amount
            else:
                slice_qty = floor_to_step(slice_qty, None)
            if slice_qty <= 0:
                continue
            tp_price = float(tp.price)
            if info is not None:
                psnap = snap_price_for_market(
                    tp_price, info, side=signal.side, kind="take_profit"
                )
                if psnap.ok and psnap.price is not None:
                    tp_price = psnap.price
            cid = make_client_order_id(signal.id, f"tp{i+1}", 0)
            try:
                order = self.adapter.place_take_profit(
                    symbol,
                    close_side,
                    slice_qty,
                    tp_price,
                    client_order_id=cid,
                    reduce_only=reduce_only,
                )
                remember_order(
                    self.conn,
                    client_order_id=cid,
                    exchange_order_id=str(order.get("id")) if order.get("id") else None,
                    signal_id=signal.id,
                    leg=f"tp{i+1}",
                    symbol=symbol,
                    side=close_side,
                    status=str(order.get("status")),
                    qty=slice_qty,
                    price=tp_price,
                )
                out["tps"].append(order)
                placed_any = True
                remaining = max(0.0, remaining - slice_qty)
            except Exception as exc:
                logger.error("TP%d placement failed signal=%s: %s", i + 1, signal.id, exc)
                out.setdefault("tp_errors", []).append(str(exc))
                from signalpilot.exchange.venue_error import parse_from_exception

                err_info = parse_from_exception(exc)
                self._record_order_event(
                    intent="place",
                    outcome="failure",
                    signal_id=signal.id,
                    symbol=symbol,
                    side=close_side,
                    leg=f"tp{i+1}",
                    client_order_id=cid,
                    qty=slice_qty,
                    price=tp_price,
                    venue_code=err_info.official_code,
                    venue_message=err_info.message,
                    request_id=err_info.request_id,
                    http_status=err_info.http_status,
                    detail=err_info.safe_text,
                )

        if not placed_any and remaining > 0 and tps_list:
            tp_price = float(tps_list[0].price)
            tp_qty = remaining
            if info is not None:
                tsnap = snap_amount_for_market(tp_qty, info)
                if tsnap.ok and tsnap.amount is not None:
                    tp_qty = tsnap.amount
                psnap = snap_price_for_market(
                    tp_price, info, side=signal.side, kind="take_profit"
                )
                if psnap.ok and psnap.price is not None:
                    tp_price = psnap.price
            if tp_qty > 0:
                cid = make_client_order_id(signal.id, "tp1", 0)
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
                        leg="tp1",
                        symbol=symbol,
                        side=close_side,
                        status=str(order.get("status")),
                        qty=tp_qty,
                        price=tp_price,
                    )
                    out["tps"].append(order)
                except Exception as exc:
                    logger.error("TP1 fallback placement failed signal=%s: %s", signal.id, exc)
                    out.setdefault("tp_errors", []).append(str(exc))
                    from signalpilot.exchange.venue_error import parse_from_exception

                    err_info = parse_from_exception(exc)
                    self._record_order_event(
                        intent="place",
                        outcome="failure",
                        signal_id=signal.id,
                        symbol=symbol,
                        side=close_side,
                        leg="tp1",
                        client_order_id=cid,
                        qty=tp_qty,
                        price=tp_price,
                        venue_code=err_info.official_code,
                        venue_message=err_info.message,
                        request_id=err_info.request_id,
                        http_status=err_info.http_status,
                        detail=err_info.safe_text,
                    )
        _ = entry_avg
        return out

    def _occupied_signal_ids(self) -> set[str]:
        ids = set(self.sizer.book.signal_ids())
        ids.update(self._symbol_by_signal.keys())
        for pos in storage.list_open_positions(self.conn):
            sid = str(pos.get("signal_id") or "")
            if sid:
                ids.add(sid)
        for order in storage.list_open_orders(self.conn):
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
            sym = signal_to_ccxt_symbol(str(pos.get("symbol") or "")) or str(pos.get("symbol") or "")
            if sid and sym:
                symbol_by_id.setdefault(sid, sym)
        for order in storage.list_open_orders(self.conn):
            leg = str(order.get("leg") or "").lower()
            if leg != "entry" and not leg.startswith("entry"):
                continue
            sid = str(order.get("signal_id") or "")
            sym = signal_to_ccxt_symbol(str(order.get("symbol") or "")) or str(order.get("symbol") or "")
            if sid and sym:
                symbol_by_id.setdefault(sid, sym)
        counts: dict[str, int] = {}
        for sid in ids:
            sym = symbol_by_id.get(sid)
            if not sym:
                continue
            counts[sym] = counts.get(sym, 0) + 1
        return ids, counts

    def _near_entry_block_reason(
        self, signal: NormalizedSignal, symbol: str, *, follow: bool
    ) -> str | None:
        if not follow:
            if self._entry_price_allowed(signal, symbol):
                return None
            return "price_outside_entry_zone"
        try:
            last = float(self.adapter.fetch_ticker(symbol).get("last") or 0.0)
            ok, reason = price_is_near_entry(
                signal, last, max_slippage_pct=self.config.entry.max_slippage_pct
            )
        except Exception:
            ok, reason = False, "entry_price_unavailable"
        if ok:
            return None
        return near_entry_skip_reason(
            reason or "price_not_near_entry",
            age_seconds=signal_age_seconds(signal),
            grace_seconds=FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS,
        )

    def _insufficient_free_margin(self, sizing) -> str | None:
        needed = sizing.margin_usdt
        if needed is None:
            return None
        fetch_avail = getattr(self.adapter, "fetch_available_quote", None)
        if not callable(fetch_avail):
            return None
        try:
            free = float(fetch_avail("USDT"))
        except Exception:
            return "free_margin_unavailable"
        if needed > free + 1e-9:
            return "insufficient_free_margin"
        return None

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
            signal, last, max_slippage_pct=self.config.entry.max_slippage_pct
        )
        return ok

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
                venue=venue, market_type=market_type, info=info, source=f"{venue}.{market_type}.load_markets"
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
