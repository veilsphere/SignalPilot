"""Position sizing by per-strategy ACCOUNT risk.

    notional = equity * (account_risk_pct / 100) / effective_stop_distance
    effective_stop_distance = |entry - initial_stop| / entry + 2 * fee + slippage

Terminology (do not mix up):
  * ``account_risk_pct`` - % of the account to lose if the stop is hit. Drives size.
  * the payload's own ``risk_pct`` - stop distance in %. Never read here.

Leverage only changes margin (``notional / leverage``); it never changes risk.
Paper, testnet and live all run this exact code; there is no mode branch.
No indicators and no market data are used - only signal metadata and exchange limits.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Literal

from signalpilot.config import SizingConfig
from signalpilot.risk.limits import OpenPosition, OpenRiskBook
from signalpilot.risk.settings import (
    RiskSizingSettings,
    load_risk_settings,
    normalize_strategy_key,
)
from signalpilot.signals.models import NormalizedSignal

logger = logging.getLogger("signalpilot.risk.sizing")

RiskSource = Literal["override", "signal", "default"]


@dataclass(frozen=True)
class MarketLimits:
    """Exchange order constraints (from ccxt market info). 0 / None = unconstrained."""

    min_amount: float = 0.0
    min_cost: float = 0.0  # minimum notional in quote currency
    amount_step: float | None = None
    amount_increment: str | None = None  # exact base increment, preferred over float step


@dataclass(frozen=True)
class RiskPctChoice:
    pct: float
    source: RiskSource
    clamped: bool = False
    raw: float | None = None  # value before clamping


@dataclass(frozen=True)
class SizingResult:
    ok: bool
    quantity: float | None = None
    notional_usdt: float | None = None
    reject_reason: str | None = None
    # Diagnostics (always filled when known, also on rejects).
    strategy_id: str | None = None
    account_risk_pct: float | None = None
    risk_source: RiskSource | None = None
    risk_clamped: bool = False
    entry: float | None = None
    stop: float | None = None
    stop_distance_pct: float | None = None  # |entry-stop|/entry, in %
    effective_stop_distance_pct: float | None = None  # + fees and slippage, in %
    margin_usdt: float | None = None
    risk_usdt: float | None = None  # actual risk of the (rounded) size
    leverage: int = 1


def _valid_pct(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f <= 0:
        return None
    return f


def _follow_api_per_trade_ceiling(
    settings: RiskSizingSettings,
    sizing: SizingConfig | None,
) -> float:
    """Tightest local per-trade cap under follow_api (never size up past locals)."""
    ceiling = settings.max_risk_pct
    if sizing is not None and sizing.risk_pct > 0:
        ceiling = min(ceiling, sizing.risk_pct)
    return ceiling


def resolve_account_risk_pct(
    signal: NormalizedSignal,
    settings: RiskSizingSettings,
    *,
    follow_api: bool = False,
    sizing: SizingConfig | None = None,
) -> RiskPctChoice:
    """override (by strategy_id) > signal.account_risk_pct > default; then clamp.

    When follow_api is on, the API risk is used if present (no local strategy
    override). Clamp order: API/default risk down to min(max_risk_pct, sizing.risk_pct).
    """
    raw: float | None
    source: RiskSource
    if follow_api:
        from_signal = _valid_pct(signal.account_risk_pct)
        if from_signal is None and signal.account_risk_frac is not None:
            from_signal = _valid_pct(signal.account_risk_frac * 100.0)
        if from_signal is not None:
            raw, source = from_signal, "signal"
        else:
            raw, source = settings.default_risk_pct, "default"
        ceiling = _follow_api_per_trade_ceiling(settings, sizing)
        pct = min(raw, ceiling)
        return RiskPctChoice(pct=pct, source=source, clamped=pct != raw, raw=raw)
    override = None
    if signal.strategy_id is not None:
        override = settings.overrides.get(normalize_strategy_key(signal.strategy_id))
    if override is not None:
        raw, source = override, "override"
    else:
        from_signal = _valid_pct(signal.account_risk_pct)
        if from_signal is not None:
            raw, source = from_signal, "signal"
        else:
            raw, source = settings.default_risk_pct, "default"
    pct = min(max(raw, settings.min_risk_pct), settings.max_risk_pct)
    return RiskPctChoice(pct=pct, source=source, clamped=pct != raw, raw=raw)


def floor_to_step(qty: float, step: float | None) -> float:
    """Round DOWN to the exchange step (Decimal so 0.3 / 0.1 never floors to 0.2)."""
    if not step or step <= 0:
        return qty
    q = Decimal(repr(round(qty, 12)))
    s = Decimal(repr(step))
    return float((q / s).to_integral_value(rounding=ROUND_FLOOR) * s)


def ceil_to_step(qty: float, step: float | None) -> float:
    """Round UP to the exchange step."""
    if not step or step <= 0:
        return qty
    q = Decimal(repr(round(qty, 12)))
    s = Decimal(repr(step))
    return float((q / s).to_integral_value(rounding=ROUND_CEILING) * s)


def _bumped_min_lot_qty(
    settings: RiskSizingSettings,
    limits: MarketLimits,
    *,
    entry: float,
    eff_dist: float,
    equity: float,
) -> float | None:
    if not settings.bump_to_min_lot or limits.min_amount <= 0:
        return None
    step = limits.amount_increment or limits.amount_step
    qty = ceil_to_step(limits.min_amount, float(step) if step not in (None, "") else None)
    if qty < limits.min_amount:
        qty = limits.min_amount
    risk_pct = qty * entry * eff_dist / equity * 100.0
    if risk_pct <= settings.max_risk_pct + 1e-12:
        return qty
    return None


def _reject(reason: str, **kw: object) -> SizingResult:
    return SizingResult(ok=False, reject_reason=reason, **kw)  # type: ignore[arg-type]


def size_position(
    signal: NormalizedSignal,
    *,
    equity: float,
    config: SizingConfig,
    entry_ref: float | None = None,
    settings: RiskSizingSettings | None = None,
    limits: MarketLimits | None = None,
    leverage: int = 1,
    follow_api: bool = False,
) -> SizingResult:
    """Compute order size for one signal. Pure: no logging, no book, no I/O."""
    if config.mode != "risk_pct":
        raise NotImplementedError(f"sizing.mode={config.mode!r} is not implemented (use risk_pct)")
    settings = settings or load_risk_settings()
    leverage = max(1, int(leverage))
    sid = signal.strategy_id
    choice = resolve_account_risk_pct(
        signal, settings, follow_api=follow_api, sizing=config if follow_api else None
    )
    base = {
        "strategy_id": sid,
        "account_risk_pct": choice.pct,
        "risk_source": choice.source,
        "risk_clamped": choice.clamped,
        "leverage": leverage,
    }

    if not math.isfinite(equity) or equity <= 0:
        return _reject("invalid_equity", **base)
    if signal.side is None:
        return _reject("unknown_side", **base)

    entry = entry_ref
    if entry is None:
        entry = signal.entry
    if entry is None and signal.entry_zone is not None:
        entry = (signal.entry_zone.low + signal.entry_zone.high) / 2.0
    if entry is None and signal.entries:
        entry = signal.entries[0]
    if entry is None or not math.isfinite(entry) or entry <= 0:
        return _reject("no_entry", **base)

    stop = signal.initial_sl if signal.initial_sl is not None else signal.sl
    if stop is None or not math.isfinite(stop) or stop <= 0:
        return _reject("no_stop", entry=entry, **base)
    base["entry"], base["stop"] = entry, stop

    if (signal.side == "long" and stop >= entry) or (signal.side == "short" and stop <= entry):
        reason = "zero_stop_distance" if stop == entry else "stop_wrong_side"
        return _reject(reason, **base)

    raw_dist = abs(entry - stop) / entry
    eff_dist = raw_dist + settings.round_trip_cost_pct / 100.0
    base["stop_distance_pct"] = raw_dist * 100.0
    base["effective_stop_distance_pct"] = eff_dist * 100.0

    # Clamp order (follow_api): per-trade risk → risk/stop notional → API position_notional_pct.
    notional = equity * (choice.pct / 100.0) / eff_dist
    if follow_api:
        pnp = signal.position_notional_pct
        if pnp is not None and math.isfinite(pnp) and pnp > 0:
            cap = equity * pnp / 100.0
            if cap < notional:
                notional = cap
    if config.max_notional_usdt is not None:
        notional = min(notional, config.max_notional_usdt)
    raw_qty = notional / entry
    step = None
    if limits is not None:
        step = limits.amount_increment or limits.amount_step
    if follow_api and step:
        from signalpilot.exchange.precision import snap_base_amount

        snapped = snap_base_amount(
            raw_qty,
            amount_step=step,
            min_amount=limits.min_amount if limits else None,
        )
        if not snapped.ok:
            reject_reason = snapped.reject_reason or "below_min_amount"
            if reject_reason == "below_min_amount" and limits is not None:
                bumped = _bumped_min_lot_qty(
                    settings, limits, entry=entry, eff_dist=eff_dist, equity=equity
                )
                if bumped is not None:
                    qty = bumped
                else:
                    return _reject("below_min_amount", **base)
            else:
                return _reject(reject_reason, **base)
        else:
            qty = float(snapped.amount or 0.0)
    else:
        qty = floor_to_step(raw_qty, float(step) if step not in (None, "") else None)

    if limits is not None:
        if qty <= 0:
            return _reject("below_min_size", **base)
        if limits.min_amount and qty < limits.min_amount:
            bumped = _bumped_min_lot_qty(
                settings, limits, entry=entry, eff_dist=eff_dist, equity=equity
            )
            if bumped is not None:
                qty = bumped
            else:
                return _reject("below_min_amount", **base)
        if limits.min_cost and qty * entry < limits.min_cost:
            return _reject("below_min_cost", **base)
    if qty <= 0:
        return _reject("below_min_size", **base)

    notional = qty * entry
    margin = notional / leverage
    if margin > equity:
        return _reject("margin_exceeds_equity", **base)

    return SizingResult(
        ok=True,
        quantity=qty,
        notional_usdt=notional,
        margin_usdt=margin,
        risk_usdt=notional * eff_dist,
        **base,  # type: ignore[arg-type]
    )


class PositionSizer:
    """Sizing + total-open-risk cap + per-trade ledger, with one log line per decision.

    Places no orders. Call ``plan_entry`` when a signal opens, ``partial_close`` for each
    partial TP, ``mark_breakeven`` when the stop moves to entry, ``close`` on full exit.
    """

    def __init__(
        self,
        *,
        config: SizingConfig,
        settings: RiskSizingSettings | None = None,
        leverage: int = 1,
        book: OpenRiskBook | None = None,
    ) -> None:
        self.config = config
        self.settings = settings or load_risk_settings()
        self.leverage = max(1, int(leverage))
        self.book = book or OpenRiskBook()

    def _binding_total_open_cap_pct(self, max_portfolio_risk_pct: float | None) -> float:
        cap_pct = self.settings.max_total_open_risk_pct
        if max_portfolio_risk_pct is not None and max_portfolio_risk_pct < cap_pct:
            cap_pct = max_portfolio_risk_pct
        return cap_pct

    def plan_entry(
        self,
        signal: NormalizedSignal,
        *,
        equity: float,
        limits: MarketLimits | None = None,
        entry_ref: float | None = None,
        follow_api: bool = False,
        max_portfolio_risk_pct: float | None = None,
    ) -> SizingResult:
        cap_pct_log = self._binding_total_open_cap_pct(max_portfolio_risk_pct)
        if signal.id in self.book:
            res = _reject(
                "already_open",
                strategy_id=signal.strategy_id,
                leverage=self.leverage,
            )
            self._log_skip(signal, res, equity, cap_pct=cap_pct_log)
            return res

        res = size_position(
            signal,
            equity=equity,
            config=self.config,
            entry_ref=entry_ref,
            settings=self.settings,
            limits=limits,
            leverage=self.leverage,
            follow_api=follow_api,
        )
        if not res.ok:
            self._log_skip(signal, res, equity, cap_pct=cap_pct_log)
            return res

        assert res.risk_usdt is not None and res.quantity is not None
        cap_pct = cap_pct_log
        binding = "max_total_open_risk"
        max_open = self.settings.max_total_open_risk_pct
        if max_portfolio_risk_pct is not None and max_portfolio_risk_pct < max_open:
            binding = "max_portfolio_risk_pct"
        if self.book.would_exceed(
            new_risk_usdt=res.risk_usdt,
            equity=equity,
            max_total_pct=cap_pct,
        ):
            if follow_api:
                clamped = _clamp_to_remaining_risk(
                    res,
                    equity=equity,
                    book_risk_usdt=self.book.total_open_risk_usdt(),
                    max_total_pct=cap_pct,
                    limits=limits,
                    reject_reason=binding,
                )
                if not clamped.ok:
                    self._log_skip(signal, clamped, equity, cap_pct=cap_pct)
                    return clamped
                res = clamped
            else:
                capped = SizingResult(
                    **{**res.__dict__, "ok": False, "reject_reason": binding}
                )
                self._log_skip(signal, capped, equity, cap_pct=cap_pct)
                return capped

        self.book.add(
            OpenPosition(
                signal_id=signal.id,
                strategy_id=signal.strategy_id,
                initial_qty=res.quantity,
                remaining_qty=res.quantity,
                initial_risk_usdt=res.risk_usdt,
            )
        )
        self._log_ok(signal, res, equity, cap_pct=cap_pct)
        return res

    def partial_close(
        self,
        signal_id: str,
        fraction: float,
        *,
        amount_step: float | None = None,
        final: bool = False,
    ) -> float:
        """Quantity to close = ``fraction`` of the ENTRY size (not of what is left).

        ``final=True`` closes whatever remains (absorbs step-rounding dust). Returns 0.0 if
        the position is unknown or the rounded quantity is 0. The book is updated.
        """
        pos = self.book.get(signal_id)
        if pos is None:
            return 0.0
        if final:
            qty = pos.remaining_qty
        else:
            if not math.isfinite(fraction) or fraction <= 0:
                return 0.0
            qty = floor_to_step(pos.initial_qty * min(fraction, 1.0), amount_step)
            qty = min(qty, pos.remaining_qty)
        if qty <= 0:
            return 0.0
        return self.book.reduce(signal_id, qty)

    def mark_breakeven(self, signal_id: str) -> bool:
        """Stop moved to entry: this trade no longer counts toward the total-risk cap."""
        ok = self.book.mark_breakeven(signal_id)
        if ok:
            logger.info(
                "risk release signal=%s reason=breakeven total_open_risk_usdt=%.4f",
                signal_id,
                self.book.total_open_risk_usdt(),
            )
        return ok

    def close(self, signal_id: str) -> None:
        self.book.close(signal_id)

    # -- logging -------------------------------------------------------------------

    def _log_ok(
        self,
        signal: NormalizedSignal,
        r: SizingResult,
        equity: float,
        *,
        cap_pct: float,
    ) -> None:
        logger.info(
            "sizing ok signal=%s strategy_id=%s symbol=%s side=%s "
            "account_risk_pct=%.4f source=%s clamped=%s "
            "stop_distance_pct=%.4f effective_stop_distance_pct=%.4f "
            "qty=%.8f notional=%.4f margin=%.4f leverage=%d risk_usdt=%.4f "
            "total_open_risk_pct=%.4f cap_pct=%.2f",
            signal.id,
            r.strategy_id,
            signal.symbol,
            signal.side,
            r.account_risk_pct,
            r.risk_source,
            r.risk_clamped,
            r.stop_distance_pct,
            r.effective_stop_distance_pct,
            r.quantity,
            r.notional_usdt,
            r.margin_usdt,
            r.leverage,
            r.risk_usdt,
            self.book.total_open_risk_pct(equity),
            cap_pct,
        )

    def _log_skip(
        self,
        signal: NormalizedSignal,
        r: SizingResult,
        equity: float,
        *,
        cap_pct: float,
    ) -> None:
        logger.warning(
            "sizing skip signal=%s strategy_id=%s symbol=%s side=%s reason=%s "
            "account_risk_pct=%s source=%s stop_distance_pct=%s new_risk_usdt=%s "
            "open_risk_pct=%.4f cap_pct=%.2f",
            signal.id,
            r.strategy_id,
            signal.symbol,
            signal.side,
            r.reject_reason,
            _fmt(r.account_risk_pct),
            r.risk_source,
            _fmt(r.stop_distance_pct),
            _fmt(r.risk_usdt),
            self.book.total_open_risk_pct(equity),
            cap_pct,
        )



def _clamp_to_remaining_risk(
    res: SizingResult,
    *,
    equity: float,
    book_risk_usdt: float,
    max_total_pct: float,
    limits: MarketLimits | None,
    reject_reason: str,
) -> SizingResult:
    """Shrink size to the remaining open-risk budget, or reject if it cannot fit."""
    if equity <= 0 or res.quantity is None or res.risk_usdt is None or res.risk_usdt <= 0:
        return SizingResult(**{**res.__dict__, "ok": False, "reject_reason": reject_reason})
    remaining = max_total_pct / 100.0 * equity - book_risk_usdt
    if remaining <= 1e-12:
        return SizingResult(**{**res.__dict__, "ok": False, "reject_reason": reject_reason})
    scale = remaining / res.risk_usdt
    if scale >= 1.0 - 1e-12:
        return res
    raw_qty = res.quantity * scale
    step = None
    if limits is not None:
        step = limits.amount_increment or limits.amount_step
    qty = floor_to_step(raw_qty, float(step) if step not in (None, "") else None)
    if qty <= 0:
        return SizingResult(**{**res.__dict__, "ok": False, "reject_reason": reject_reason})
    if limits is not None:
        if limits.min_amount and qty < limits.min_amount:
            return SizingResult(**{**res.__dict__, "ok": False, "reject_reason": reject_reason})
        if res.entry and limits.min_cost and qty * res.entry < limits.min_cost:
            return SizingResult(**{**res.__dict__, "ok": False, "reject_reason": reject_reason})
    ratio = qty / res.quantity if res.quantity else 0.0
    notional = (res.notional_usdt or 0.0) * ratio
    margin = (res.margin_usdt or 0.0) * ratio
    risk_usdt = res.risk_usdt * ratio
    return SizingResult(
        **{
            **res.__dict__,
            "ok": True,
            "quantity": qty,
            "notional_usdt": notional,
            "margin_usdt": margin,
            "risk_usdt": risk_usdt,
            "risk_clamped": True,
            "reject_reason": None,
        }
    )


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"
