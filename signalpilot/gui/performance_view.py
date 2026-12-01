"""View model for the performance page — real stored or computed fields only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from signalpilot.config import AppConfig, Mode
from signalpilot.gui.orders_view import live_open_orders
from signalpilot.gui.overview_data import beginner_stats
from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry
from signalpilot.storage import db as storage
from signalpilot.storage.db import PersistedRiskState


@dataclass(frozen=True)
class PerformanceView:
    has_history: bool
    session_pnl: float | None
    week_pnl: float | None
    week_anchor: str | None
    notional: float
    open_positions: int
    open_orders: int
    equity_high_water: float | None
    win_rate: float | None
    signals_taken: int
    signals_skipped: int
    tp_hits: int
    updated_iso: str | None
    killed: bool
    kill_reason: str | None
    is_paper: bool
    mode_value: str
    exchange_name: str
    market_type: str
    balance_amount: float | None
    balance_label_key: str | None
    balance_unavailable: bool


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def load_risk_updated_at(conn: Any) -> str | None:
    try:
        row = conn.execute("SELECT updated_at FROM risk_state WHERE id = 1").fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    try:
        value = row["updated_at"]
    except (KeyError, IndexError, TypeError):
        value = row[0] if row else None
    return _optional_text(value)


def build_performance_view(
    conn: Any,
    *,
    cfg: AppConfig,
    risk: PersistedRiskState | None = None,
    stats: dict[str, Any] | None = None,
    positions: list[dict[str, Any]] | None = None,
    orders: list[dict[str, Any]] | None = None,
    balance: dict[str, Any] | None = None,
) -> PerformanceView:
    """Assemble presentation data from stored records. Missing fields stay omitted."""
    if risk is None:
        risk = storage.load_risk_state(conn)
    raw_session = float(risk.session_realized_pnl or 0.0)
    if stats is None:
        stats = beginner_stats(conn, session_pnl=raw_session)
    has_history = bool(stats.get("has_history"))
    if positions is None:
        positions = storage.list_open_positions(conn)
    if orders is None:
        orders = live_open_orders(conn)

    registry = PortfolioRiskRegistry()
    registry.refresh(conn, venue=cfg.exchange.name)
    notional = float(registry.total_notional_usdt())

    taken = int(stats.get("signals_taken") or 0)
    win_rate: float | None = None
    if has_history and taken > 0:
        win_rate = float(stats.get("tp_hits") or 0) / taken * 100.0

    week_anchor = _optional_text(risk.week_anchor_iso)
    week_pnl = float(risk.week_realized_pnl or 0.0) if week_anchor else None

    equity = risk.equity_high_water
    equity_hw = float(equity) if equity is not None else None

    bal_amount: float | None = None
    bal_key: str | None = None
    bal_unavail = True
    if balance is not None:
        raw_amount = balance.get("amount")
        bal_amount = None if raw_amount is None else float(raw_amount)
        bal_key = _optional_text(balance.get("label_key"))
        bal_unavail = bool(balance.get("unavailable", raw_amount is None))

    return PerformanceView(
        has_history=has_history,
        session_pnl=raw_session if has_history else None,
        week_pnl=week_pnl,
        week_anchor=week_anchor,
        notional=notional,
        open_positions=len(positions),
        open_orders=len(orders),
        equity_high_water=equity_hw,
        win_rate=win_rate,
        signals_taken=taken,
        signals_skipped=int(stats.get("signals_skipped") or 0),
        tp_hits=int(stats.get("tp_hits") or 0),
        updated_iso=load_risk_updated_at(conn),
        killed=bool(risk.killed),
        kill_reason=_optional_text(risk.reason),
        is_paper=cfg.mode == Mode.paper,
        mode_value=cfg.mode.value,
        exchange_name=cfg.exchange.name,
        market_type=str(cfg.exchange.market_type),
        balance_amount=bal_amount,
        balance_label_key=bal_key,
        balance_unavailable=bal_unavail,
    )
