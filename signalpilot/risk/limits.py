"""Account-level risk limits and kill switches.

Phase 0: stub types. Phase 3 persists kill state so restarts do not reopen.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class KillReason(str, Enum):
    daily_loss = "daily_loss"
    max_drawdown = "max_drawdown"
    manual = "manual"


@dataclass
class RiskState:
    killed: bool = False
    reason: KillReason | None = None
    equity_high_water: float | None = None


@dataclass
class OpenPosition:
    """One sized trade. Size is fixed at entry; partial closes only shrink ``remaining_qty``."""

    signal_id: str
    strategy_id: str | None
    initial_qty: float
    remaining_qty: float
    initial_risk_usdt: float
    breakeven: bool = False

    @property
    def open_risk_usdt(self) -> float:
        """Risk still on the table: 0 once the stop is at breakeven, else prorated by size left."""
        if self.breakeven or self.initial_qty <= 0:
            return 0.0
        return self.initial_risk_usdt * (self.remaining_qty / self.initial_qty)


class OpenRiskBook:
    """In-memory ledger of open trades used for the total-open-risk cap."""

    def __init__(self) -> None:
        self._positions: dict[str, OpenPosition] = {}

    def __contains__(self, signal_id: str) -> bool:
        return signal_id in self._positions

    def get(self, signal_id: str) -> OpenPosition | None:
        return self._positions.get(signal_id)

    def total_open_risk_usdt(self) -> float:
        return sum(p.open_risk_usdt for p in self._positions.values())

    def total_open_risk_pct(self, equity: float) -> float:
        return 0.0 if equity <= 0 else self.total_open_risk_usdt() / equity * 100.0

    def would_exceed(self, *, new_risk_usdt: float, equity: float, max_total_pct: float) -> bool:
        """True if adding ``new_risk_usdt`` pushes summed open risk above the cap."""
        if equity <= 0:
            return True
        total = (self.total_open_risk_usdt() + new_risk_usdt) / equity * 100.0
        # 1e-9 absorbs float noise so exactly-at-cap entries are allowed.
        return total > max_total_pct + 1e-9

    def add(self, position: OpenPosition) -> None:
        self._positions[position.signal_id] = position

    def mark_breakeven(self, signal_id: str) -> bool:
        pos = self._positions.get(signal_id)
        if pos is None:
            return False
        pos.breakeven = True
        return True

    def reduce(self, signal_id: str, qty: float) -> float:
        """Apply a partial close; returns qty actually removed (never more than remaining)."""
        pos = self._positions.get(signal_id)
        if pos is None:
            return 0.0
        taken = max(0.0, min(float(qty), pos.remaining_qty))
        pos.remaining_qty = max(0.0, pos.remaining_qty - taken)
        if pos.remaining_qty <= 1e-12:
            del self._positions[signal_id]
        return taken

    def close(self, signal_id: str) -> None:
        self._positions.pop(signal_id, None)


def check_can_open_new(*, state: RiskState, open_positions: int, max_concurrent: int) -> bool:
    """Return False if kill switch or concurrency caps block a new entry."""
    if state.killed:
        return False
    return open_positions < max_concurrent
