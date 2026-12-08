"""Account-level risk limits and kill switches (persisted across restarts)."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from signalpilot.config import RiskConfig, SafetyConfig
from signalpilot.risk.portfolio_guards import (
    OpenBookSnapshot,
    PortfolioEntryGuard,
    PortfolioGuardState,
    close_looks_like_sl,
    next_utc_midnight,
)
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


class KillReason(StrEnum):
    daily_loss = "daily_loss"
    weekly_loss = "weekly_loss"
    max_drawdown = "max_drawdown"
    manual = "manual"


@dataclass
class RiskState:
    killed: bool = False
    reason: KillReason | None = None
    equity_high_water: float | None = None
    session_realized_pnl: float = 0.0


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

    def open_count(self) -> int:
        return len(self._positions)

    def signal_ids(self) -> frozenset[str]:
        return frozenset(self._positions)

    def count_for_symbol(self, symbol: str, symbol_by_signal: dict[str, str]) -> int:
        return sum(1 for sid in self._positions if symbol_by_signal.get(sid) == symbol)


def check_can_open_new(*, state: RiskState, open_positions: int, max_concurrent: int) -> bool:
    """Return False if kill switch or concurrency caps block a new entry."""
    if state.killed:
        return False
    return open_positions < max_concurrent


class RiskGuard:
    """Persisted kill switch + concurrency / daily-loss / drawdown / portfolio gates."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        config: RiskConfig,
        *,
        safety: SafetyConfig | None = None,
        exchange_market_type: str = "spot",
    ) -> None:
        self.conn = conn
        self.config = config
        self.safety = safety
        persisted = storage.load_risk_state(conn)
        reason: KillReason | None = None
        if persisted.reason:
            try:
                reason = KillReason(persisted.reason)
            except ValueError:
                # Unknown/legacy reason must not crash worker start-up; the kill
                # flag itself (persisted.killed) is still honoured.
                reason = KillReason.manual if persisted.killed else None
        self.state = RiskState(
            killed=persisted.killed,
            reason=reason,
            equity_high_water=persisted.equity_high_water,
            session_realized_pnl=persisted.session_realized_pnl,
        )
        self._week_anchor = persisted.week_anchor_iso
        self._week_pnl = persisted.week_realized_pnl
        pause_until = None
        if persisted.entries_paused_until:
            try:
                pause_until = datetime.fromisoformat(persisted.entries_paused_until)
                if pause_until.tzinfo is None:
                    pause_until = pause_until.replace(tzinfo=UTC)
            except ValueError:
                pause_until = None
        self.portfolio = PortfolioEntryGuard(
            config,
            safety,
            exchange_market_type=exchange_market_type,
            state=PortfolioGuardState(
                day_anchor_iso=persisted.day_anchor_iso,
                day_start_equity=persisted.day_start_equity,
                day_realized_pnl=persisted.day_realized_pnl,
                entries_paused_until=pause_until,
                consecutive_sl_losses=persisted.consecutive_sl_losses,
            ),
        )

    def _persist(self) -> None:
        pause = self.portfolio.state.entries_paused_until
        storage.save_risk_state(
            self.conn,
            storage.PersistedRiskState(
                killed=self.state.killed,
                reason=self.state.reason.value if self.state.reason else None,
                equity_high_water=self.state.equity_high_water,
                session_realized_pnl=self.state.session_realized_pnl,
                week_anchor_iso=self._week_anchor,
                week_realized_pnl=self._week_pnl,
                config_version=self.config.config_version,
                day_anchor_iso=self.portfolio.state.day_anchor_iso,
                day_start_equity=self.portfolio.state.day_start_equity,
                day_realized_pnl=self.portfolio.state.day_realized_pnl,
                entries_paused_until=pause.isoformat() if pause else None,
                consecutive_sl_losses=self.portfolio.state.consecutive_sl_losses,
            ),
        )

    def kill(self, reason: KillReason) -> None:
        self.state.killed = True
        self.state.reason = reason
        self._persist()
        logger.error("KILL SWITCH engaged reason=%s", reason.value)

    def reset_kill(self) -> None:
        """Manual reset for drawdown / operator kill. Also clears soft entry pauses."""
        self.state.killed = False
        self.state.reason = None
        self.portfolio.clear_pause()
        self.portfolio.state.consecutive_sl_losses = 0
        self._persist()

    def observe_equity(self, equity: float) -> None:
        if not (equity > 0):
            return
        now = datetime.now(UTC)
        self.portfolio.state.ensure_day(now=now, equity=equity)
        if self.portfolio.state.day_start_equity is None:
            self.portfolio.state.day_start_equity = equity
        hw = self.state.equity_high_water
        if hw is None or equity > hw:
            self.state.equity_high_water = equity
            self._persist()
            return
        assert hw is not None
        dd_pct = (hw - equity) / hw * 100.0
        if dd_pct >= self.config.max_drawdown_pct:
            self.kill(KillReason.max_drawdown)
            return
        self._persist()

    def record_realized_pnl(
        self,
        pnl: float,
        *,
        equity: float,
        via_sl: bool = False,
        now: datetime | None = None,
    ) -> None:
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        week_start = (current - timedelta(days=current.weekday())).date().isoformat()
        if self._week_anchor != week_start:
            self._week_anchor = week_start
            self._week_pnl = 0.0
        self._week_pnl += pnl
        self.state.session_realized_pnl += pnl
        self.portfolio.record_close(via_sl=via_sl, realized_pnl=pnl, equity=equity, now=current)
        self._persist()

        if equity > 0:
            # Weekly loss remains a hard kill.
            week_loss_pct = -self._week_pnl / equity * 100.0
            if self._week_pnl < 0 and week_loss_pct >= self.config.weekly_loss_limit_pct:
                self.kill(KillReason.weekly_loss)
                return
            start = self.portfolio.state.day_start_equity or equity
            day_loss_pct = -self.portfolio.state.day_realized_pnl / start * 100.0
            if (
                self.portfolio.state.day_realized_pnl < 0
                and day_loss_pct >= self.config.daily_loss_limit_pct
            ):
                if self.config.on_daily_limit == "flatten":
                    self.kill(KillReason.daily_loss)
                else:
                    # stop_new: soft pause until next UTC day
                    # (already set by portfolio.record_close).
                    if self.portfolio.state.entries_paused_until is None:
                        self.portfolio.pause_until(next_utc_midnight(current), reason="daily_loss")
                        self._persist()
                    logger.error(
                        "daily loss limit hit (%.2f%%); new entries paused until %s",
                        day_loss_pct,
                        self.portfolio.state.entries_paused_until,
                    )

    def can_open_new(
        self,
        *,
        open_positions: int,
        book: OpenRiskBook | None = None,
        new_risk_usdt: float = 0.0,
        equity: float | None = None,
        already_reserved: bool = False,
        signal: NormalizedSignal | None = None,
        strategy_by_signal: dict[str, str | None] | None = None,
        symbol_by_signal: dict[str, str | None] | None = None,
        unrealized_pnl: float = 0.0,
        now: datetime | None = None,
        entry_ref: float | None = None,
    ) -> tuple[bool, str | None]:
        if self.state.killed:
            return False, f"killed:{self.state.reason.value if self.state.reason else 'unknown'}"
        # Soft portfolio pause (daily loss / losing streak).
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        pause = self.portfolio.state.entries_paused_until
        if pause is not None and current < pause:
            return False, "entries_paused"

        # already_reserved: plan_entry already counted this candidate in the book.
        # Do not apply the concurrency cap to that same slot again.
        if (not already_reserved) and open_positions >= self.config.max_concurrent_positions:
            return False, "max_concurrent_positions"
        # already_reserved: the candidate's risk is already in the book (e.g. after
        # plan_entry). Check the current total only — do not add new_risk_usdt again.
        incremental = 0.0 if already_reserved else new_risk_usdt
        if book is not None and equity and equity > 0 and (already_reserved or incremental > 0):
            if book.would_exceed(
                new_risk_usdt=incremental,
                equity=equity,
                max_total_pct=self.config.max_portfolio_risk_pct,
            ):
                return False, "max_portfolio_risk_pct"

        if signal is not None and equity is not None and not already_reserved:
            snap = OpenBookSnapshot(
                signal_ids=book.signal_ids() if book is not None else frozenset(),
                strategy_by_signal=strategy_by_signal or {},
                symbol_by_signal=symbol_by_signal or {},
            )
            ok, reason = self.portfolio.check(
                signal,
                book=snap,
                equity=float(equity),
                unrealized_pnl=unrealized_pnl,
                now=current,
                entry_ref=entry_ref,
                killed=self.state.killed,
                kill_reason=self.state.reason.value if self.state.reason else None,
            )
            if not ok:
                self._persist()
                return False, reason
        return True, None

    def record_entry_accepted(self, when: datetime | None = None) -> None:
        self.portfolio.record_entry(when)
        self._persist()

    def note_close_from_audit(self, *, detail: str | None, pnl: float, equity: float) -> None:
        self.record_realized_pnl(pnl, equity=equity, via_sl=close_looks_like_sl(detail))

    def log_config_apply(self, detail: str) -> None:
        storage.append_risk_audit(
            self.conn,
            action="risk_config",
            detail=detail,
            config_version=self.config.config_version,
        )
