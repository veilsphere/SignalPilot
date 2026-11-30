"""Paper replay of normalized signals (execution path only)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Iterable

from signalpilot.config import AppConfig
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.manager import signal_to_ccxt_symbol
from signalpilot.signals.models import NormalizedSignal


@dataclass
class ReplaySummary:
    opened: int = 0
    rejected: int = 0
    reasons: dict[str, int] = field(default_factory=dict)


def replay_signals(
    cfg: AppConfig,
    conn: sqlite3.Connection,
    signals: Iterable[NormalizedSignal],
) -> ReplaySummary:
    """Feed signals through paper ExecutionManager (ticker from signal entry)."""
    broker = PaperBroker(starting_balance_usdt=cfg.paper.starting_balance_usdt)
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    summary = ReplaySummary()
    for sig in signals:
        if sig.entry is None and sig.entry_zone is None:
            summary.rejected += 1
            summary.reasons["no_entry_price"] = summary.reasons.get("no_entry_price", 0) + 1
            continue
        sym = signal_to_ccxt_symbol(sig.symbol) or "BTC/USDT"
        ref = float(sig.entry if sig.entry is not None else sig.entry_zone.low)  # type: ignore[union-attr]
        broker.set_ticker(sym, last=ref, bid=ref * 0.999, ask=ref * 1.001)
        result = mgr.handle_signal_opened(sig)
        if result.get("ok"):
            summary.opened += 1
        else:
            summary.rejected += 1
            reason = str(result.get("reason") or "unknown")
            summary.reasons[reason] = summary.reasons.get(reason, 0) + 1
    return summary