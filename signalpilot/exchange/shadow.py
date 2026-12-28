"""SHADOW mode: full analysis path, zero exchange order mutations."""

from __future__ import annotations

from typing import Any

from signalpilot.exchange.adapter import CapabilityError, ExchangeError


class ShadowExchangeWrapper:
    """Delegates reads to inner adapter; blocks create/cancel/amend."""

    _MUTATION_METHODS = frozenset(
        {
            "create_order",
            "cancel_order",
            "place_protective_stop",
            "place_take_profit",
            "edit_order",
            "withdraw",
            "transfer",
            "close_position",
        }
    )

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.venue = getattr(inner, "venue", "shadow")
        self.mode = "shadow"
        self.planned_orders: list[dict[str, Any]] = []

    def set_leverage_and_margin(self, *args: Any, **kwargs: Any) -> None:
        # Record only — never forward leverage or margin changes to a live/testnet inner.
        self.planned_orders.append(
            {"fn": "set_leverage_and_margin", "args": args, "kwargs": kwargs}
        )
        return None

    def __getattr__(self, name: str) -> Any:
        if name in self._MUTATION_METHODS:
            raise CapabilityError(f"SHADOW mode cannot call {name}")

        attr = getattr(self._inner, name)
        if name == "exchange" and attr is not None:
            return _ShadowCcxtGuard(attr)
        return attr


class _ShadowCcxtGuard:
    """Block ccxt raw exchange.create_order-style calls when reached via shadow wrapper."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if name in ("create_order", "cancel_order", "edit_order"):
            raise CapabilityError(f"SHADOW mode cannot call ccxt.{name}")
        return getattr(self._inner, name)

    def connect(self) -> None:
        self._inner.connect()

    def close(self) -> None:
        self._inner.close()

    def create_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.planned_orders.append({"fn": "create_order", "args": args, "kwargs": kwargs})
        raise CapabilityError("SHADOW mode cannot place orders")

    def cancel_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise CapabilityError("SHADOW mode cannot cancel orders")

    def place_protective_stop(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.planned_orders.append({"fn": "place_protective_stop", "kwargs": kwargs})
        raise CapabilityError("SHADOW mode cannot place protective orders")

    def place_take_profit(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.planned_orders.append({"fn": "place_take_profit", "kwargs": kwargs})
        raise CapabilityError("SHADOW mode cannot place take-profit orders")

    def set_leverage_and_margin(self, *args: Any, **kwargs: Any) -> None:
        self.planned_orders.append(
            {"fn": "set_leverage_and_margin", "args": args, "kwargs": kwargs}
        )
        return None


class BacktestExchangeError(ExchangeError):
    """Backtest adapter refuses live mutations."""


class BacktestBroker:
    """Historical replay broker: uses signal prices only (no look-ahead)."""

    venue: str = "backtest"
    mode = "backtest"

    def __init__(self, *, underlying_venue: str, fee_bps: float = 10.0) -> None:
        self.underlying_venue = underlying_venue
        self.fee_bps = fee_bps
        self._balance = 10_000.0
        self._current_time: float | None = None

    def set_simulation_time(self, ts: float) -> None:
        self._current_time = ts

    def connect(self) -> None:
        return None

    def close(self) -> None:
        return None

    def supports_client_order_id(self) -> bool:
        return True

    def sync_time(self) -> None:
        return None

    def load_markets(self) -> dict[Any, Any]:
        from signalpilot.exchange.adapter import MarketInfo

        return {
            "BTC/USDT": MarketInfo(
                symbol="BTC/USDT",
                base="BTC",
                quote="USDT",
                min_amount=0.0001,
                min_cost=10.0,
            )
        }

    def fetch_balance_quote(self, quote: str = "USDT") -> float:
        _ = quote
        return self._balance

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        return {"symbol": symbol, "last": 0.0}

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        _ = symbol
        return None

    def create_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        amount: float,
        price: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = kwargs
        if price is None and order_type == "limit":
            raise BacktestExchangeError("BACKTEST limit requires explicit price (no look-ahead)")
        fill_price = float(price or 0)
        fee = fill_price * amount * self.fee_bps / 10_000.0
        if side == "buy":
            self._balance -= fill_price * amount + fee
        else:
            self._balance += fill_price * amount - fee
        cid = kwargs.get("client_order_id") or "bt"
        return {
            "id": f"bt-{cid}",
            "clientOrderId": cid,
            "symbol": symbol,
            "status": "closed",
            "filled": amount,
            "average": fill_price,
            "fee": fee,
        }

    def fetch_order(
        self, order_id: str, symbol: str | None = None, **kwargs: Any
    ) -> dict[str, Any] | None:
        _ = order_id, symbol, kwargs
        return None

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        _ = symbol
        return []

    def cancel_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise BacktestExchangeError("BACKTEST cancel is noop in replay")

    def set_leverage_and_margin(self, *args: Any, **kwargs: Any) -> None:
        return None

    def place_protective_stop(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"id": "bt-sl", "status": "open"}

    def place_take_profit(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"id": "bt-tp", "status": "open"}

    def amount_to_precision(self, symbol: str, amount: float, price: float) -> Any:
        from signalpilot.exchange.adapter import PrecisionResult

        _ = symbol, price
        return PrecisionResult(ok=True, amount=amount)

    def price_to_precision(self, symbol: str, price: float) -> Any:
        from signalpilot.exchange.adapter import PrecisionResult

        _ = symbol
        return PrecisionResult(ok=True, price=price)
