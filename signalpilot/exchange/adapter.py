"""CCXT exchange wrapper.

Phase 0: empty interface. Phase 2 implements connect, orders, protective stops,
precision helpers, and timeout-then-reconcile idempotency.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class PrecisionResult:
    ok: bool
    amount: float | None = None
    price: float | None = None
    reject_reason: str | None = None


class ExchangeAdapter:
    """Long-lived exchange instance per process. No private orders in paper mode."""

    def __init__(self, *, venue: str, mode: Literal["paper", "testnet", "live"]) -> None:
        self.venue = venue
        self.mode = mode

    def connect(self) -> None:
        """Load credentials (testnet/live), construct ccxt client — Phase 2."""
        raise NotImplementedError("Phase 2: exchange adapter")

    def load_markets(self) -> dict[str, Any]:
        raise NotImplementedError("Phase 2: exchange adapter")

    def sync_time(self) -> None:
        raise NotImplementedError("Phase 2: exchange adapter")

    def fetch_balance_quote(self) -> float:
        raise NotImplementedError("Phase 2: exchange adapter")

    def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        raise NotImplementedError("Phase 2: exchange adapter")

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        raise NotImplementedError("Phase 2: exchange adapter")

    def create_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise NotImplementedError("Phase 2: exchange adapter")

    def amount_to_precision(self, symbol: str, amount: float, price: float) -> PrecisionResult:
        raise NotImplementedError("Phase 2: exchange adapter")

    def price_to_precision(self, symbol: str, price: float) -> PrecisionResult:
        raise NotImplementedError("Phase 2: exchange adapter")
