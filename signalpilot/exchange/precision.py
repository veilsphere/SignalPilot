"""Exact venue increment helpers. Size steps and price ticks must never be mixed.

Quantity snaps only to baseIncrement / amount_step. Limit, stop, and take-profit
prices snap only to priceIncrement / tick size, with a direction that stays on
the safe side of the intended level.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any, Literal

from signalpilot.exchange.adapter import MarketInfo, PrecisionResult

PriceKind = Literal["limit_entry", "stop", "take_profit"]
PositionSide = Literal["long", "short"]
SnapMode = Literal["nearest", "floor", "ceil"]


def increment_from_raw(raw: Any) -> Decimal | None:
    """Parse a venue increment such as ``\"0.01\"``. Reject zero or non-numeric values."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = Decimal(text)
    except Exception:
        return None
    if value <= 0:
        return None
    return value


def increment_decimals(step: Decimal) -> int:
    exp = step.normalize().as_tuple().exponent
    return -exp if isinstance(exp, int) and exp < 0 else 0


def format_increment(value: Decimal, step: Decimal) -> str:
    places = increment_decimals(step)
    quantized = value.quantize(Decimal("1").scaleb(-places) if places else Decimal("1"))
    return format(quantized, "f")


def snap_to_increment(
    value: float | int | str | Decimal,
    step: Any,
    *,
    mode: SnapMode,
) -> Decimal | None:
    """Snap ``value`` to ``step``. Returns None when the increment is missing or invalid."""
    inc = increment_from_raw(step) if not isinstance(step, Decimal) else step
    if inc is None or inc <= 0:
        return None
    try:
        raw = value if isinstance(value, Decimal) else Decimal(str(value))
    except Exception:
        return None
    units = raw / inc
    rounding = {"nearest": ROUND_HALF_UP, "floor": ROUND_FLOOR, "ceil": ROUND_CEILING}[mode]
    snapped = units.to_integral_value(rounding=rounding) * inc
    return Decimal(format_increment(snapped, inc))


def snap_base_amount(
    amount: float | int | str | Decimal,
    *,
    amount_step: Any,
    min_amount: Any = None,
) -> PrecisionResult:
    """Round size DOWN to the base increment (never round up except explicit min-lot bump).

    Never applies a price tick. If the snapped size is below ``min_amount``, the
    result is a rejected PrecisionResult and the caller must fail that order only.
    """
    snapped = snap_to_increment(amount, amount_step, mode="floor")
    if snapped is None:
        try:
            qty = float(amount)
        except (TypeError, ValueError):
            return PrecisionResult(ok=False, reject_reason="invalid_amount")
        return PrecisionResult(ok=True, amount=qty)
    minimum = increment_from_raw(min_amount)
    if minimum is not None and snapped < minimum:
        return PrecisionResult(ok=False, amount=float(snapped), reject_reason="below_min_amount")
    return PrecisionResult(ok=True, amount=float(snapped))


def price_snap_mode(side: str, kind: PriceKind) -> SnapMode:
    """Direction that does not move a stop or target onto the wrong side of the intended level.

    Long stop stays at or below the intended price; long take-profit stays at or above.
    Short stop stays at or above; short take-profit stays at or below.
    Long limit entry does not pay more than intended; short limit entry does not sell for less.
    """
    pos = str(side).strip().lower()
    if pos in {"buy"}:
        pos = "long"
    elif pos in {"sell"}:
        pos = "short"
    if kind == "stop":
        return "floor" if pos == "long" else "ceil"
    if kind == "take_profit":
        return "ceil" if pos == "long" else "floor"
    # limit_entry
    return "floor" if pos == "long" else "ceil"


def snap_market_price(
    price: float | int | str | Decimal,
    *,
    price_step: Any,
    side: str,
    kind: PriceKind,
) -> PrecisionResult:
    """Snap a limit, stop, or take-profit price to the market tick only."""
    mode = price_snap_mode(side, kind)
    snapped = snap_to_increment(price, price_step, mode=mode)
    if snapped is None:
        try:
            raw = float(price)
        except (TypeError, ValueError):
            return PrecisionResult(ok=False, reject_reason="invalid_price")
        return PrecisionResult(ok=True, price=raw)
    return PrecisionResult(ok=True, price=float(snapped))


def market_amount_step(info: MarketInfo | None) -> Any:
    if info is None:
        return None
    raw = getattr(info, "amount_increment", None)
    if raw:
        return raw
    return getattr(info, "amount_step", None)


def market_price_step(info: MarketInfo | None) -> Any:
    if info is None:
        return None
    raw = getattr(info, "price_increment", None)
    if raw:
        return raw
    return getattr(info, "price_step", None)


def snap_amount_for_market(amount: float, info: MarketInfo | None) -> PrecisionResult:
    if info is None:
        return PrecisionResult(ok=True, amount=float(amount))
    return snap_base_amount(
        amount,
        amount_step=market_amount_step(info),
        min_amount=getattr(info, "min_amount", None),
    )


def snap_price_for_market(
    price: float,
    info: MarketInfo | None,
    *,
    side: str,
    kind: PriceKind,
) -> PrecisionResult:
    if info is None:
        return PrecisionResult(ok=True, price=float(price))
    return snap_market_price(
        price,
        price_step=market_price_step(info),
        side=side,
        kind=kind,
    )
