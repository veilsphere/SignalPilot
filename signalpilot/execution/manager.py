"""Execution manager: signal → orders → protective legs.

Phase 0: stub. Phase 4 implements lifecycle, BE/trailing/time-stop, site closes.
Sizing (Phase 3) is available via ``plan_entry``; it never places orders.
"""

from __future__ import annotations

from signalpilot.config import AppConfig, ProcessState
from signalpilot.risk.sizing import MarketLimits, PositionSizer, SizingResult
from signalpilot.signals.models import NormalizedSignal


class ExecutionManager:
    """Turns accepted signals into exchange orders. Starts in stopped state."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.state: ProcessState = ProcessState.stopped
        self.sizer = PositionSizer(config=config.sizing, leverage=config.leverage)

    def start(self) -> None:
        """Transition to running. Live mode still requires CLI risk flag (Phase 0 gate)."""
        if self.state == ProcessState.killed:
            raise RuntimeError("Process is killed; reset kill switch before starting")
        self.state = ProcessState.running

    def pause(self) -> None:
        self.state = ProcessState.paused

    def stop(self) -> None:
        self.state = ProcessState.stopped

    # -- sizing hooks (no orders are placed here) ---------------------------------

    def plan_entry(
        self,
        signal: NormalizedSignal,
        *,
        equity: float,
        limits: MarketLimits | None = None,
    ) -> SizingResult:
        """Size a new entry by per-strategy account risk. Identical in paper/testnet/live."""
        return self.sizer.plan_entry(signal, equity=equity, limits=limits)

    def on_breakeven(self, signal_id: str) -> bool:
        return self.sizer.mark_breakeven(signal_id)

    def on_closed(self, signal_id: str) -> None:
        self.sizer.close(signal_id)
