"""Exchange adapter interface shared by paper, CCXT, and native REST venues."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

OrderSide = Literal["buy", "sell"]
OrderType = Literal["market", "limit"]
AdapterMode = Literal["paper", "testnet", "live"]


@dataclass(frozen=True)
class PrecisionResult:
    ok: bool
    amount: float | None = None
    price: float | None = None
    reject_reason: str | None = None


@dataclass(frozen=True)
class MarketInfo:
    """Normalized market constraints used by sizing and precision helpers."""

    symbol: str
    base: str
    quote: str
    amount_precision: int | None = None
    price_precision: int | None = None
    amount_step: float | None = None
    price_step: float | None = None
    # Exact venue increment strings (e.g. KuCoin baseIncrement / priceIncrement).
    # Prefer these over the float steps so size and price ticks are never mixed.
    amount_increment: str | None = None
    price_increment: str | None = None
    min_amount: float = 0.0
    min_cost: float = 0.0
    active: bool = True
    # USDT-M contract face value per lot (KuCoin multiplier); optional for spot.
    contract_multiplier: float | None = None


class ExchangeError(RuntimeError):
    """Adapter-level failure (network, venue reject, capability gate)."""


class SandboxUnsupportedError(ExchangeError):
    """Testnet requested but venue has no distinct sandbox URL."""


class CapabilityError(ExchangeError):
    """Requested operation is unsupported for this venue/market type."""


@runtime_checkable
class ExchangeAdapter(Protocol):
    """Long-lived exchange instance per process. Paper never hits private order APIs."""

    venue: str
    mode: AdapterMode

    def connect(self) -> None: ...

    def close(self) -> None: ...

    def load_markets(self) -> dict[str, MarketInfo]: ...

    def sync_time(self) -> None: ...

    def fetch_balance_quote(self, quote: str = "USDT") -> float: ...

    def fetch_position(self, symbol: str) -> dict[str, Any] | None: ...

    def fetch_ticker(self, symbol: str) -> dict[str, Any]: ...

    def create_order(
        self,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        amount: float,
        price: float | None = None,
        *,
        client_order_id: str | None = None,
        reduce_only: bool = False,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def fetch_order(
        self, order_id: str, symbol: str | None = None, *, client_order_id: str | None = None
    ) -> dict[str, Any] | None: ...

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]: ...

    def cancel_order(
        self,
        order_id: str,
        symbol: str | None = None,
        *,
        client_order_id: str | None = None,
        stop: bool = False,
    ) -> dict[str, Any]: ...

    def set_leverage_and_margin(
        self, symbol: str, leverage: int, margin_mode: Literal["isolated", "cross"]
    ) -> None: ...

    def place_protective_stop(
        self,
        symbol: str,
        side: OrderSide,
        amount: float,
        stop_price: float,
        *,
        client_order_id: str | None = None,
        reduce_only: bool = True,
    ) -> dict[str, Any]: ...

    def place_take_profit(
        self,
        symbol: str,
        side: OrderSide,
        amount: float,
        tp_price: float,
        *,
        client_order_id: str | None = None,
        reduce_only: bool = True,
    ) -> dict[str, Any]: ...

    def amount_to_precision(self, symbol: str, amount: float, price: float) -> PrecisionResult: ...

    def price_to_precision(self, symbol: str, price: float) -> PrecisionResult: ...

    def supports_client_order_id(self) -> bool: ...
