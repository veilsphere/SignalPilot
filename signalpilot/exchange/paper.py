"""In-process paper broker.

Phase 0: stub. Phase 2 models fills from ticker/signal price without private endpoints.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class PaperAccount:
    balance_usdt: float = 10_000.0
    positions: dict[str, dict[str, float]] = field(default_factory=dict)
    orders: list[dict[str, object]] = field(default_factory=list)


class PaperBroker:
    """Simulated exchange for paper mode."""

    def __init__(self, starting_balance_usdt: float = 10_000.0) -> None:
        self.account = PaperAccount(balance_usdt=starting_balance_usdt)

    def reset(self, starting_balance_usdt: float = 10_000.0) -> None:
        self.account = PaperAccount(balance_usdt=starting_balance_usdt)
