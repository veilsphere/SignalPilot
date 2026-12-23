"""MYT-35: resting limit at signal entry under follow_api (no slippage chase)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage


def _sig(**kwargs: object) -> NormalizedSignal:
    base: dict[str, object] = {
        "id": "limit-rest",
        "symbol": "LINKUSDT",
        "side": "short",
        "entry": 7.414,
        "sl": 7.55,
        "initial_sl": 7.55,
        # Default min_risk_pct is 0.25; 0.2% is rejected as BELOW_MIN_RISK.
        "account_risk_pct": 1.0,
        "tps": [TakeProfitLevel(price=7.2)],
        "status": "open",
        "created_at": datetime.now(UTC) - timedelta(hours=5),
        "channel": "live",
        "raw": {"id": "limit-rest", "source": "library_signal_active", "channel": "live"},
    }
    base.update(kwargs)
    return NormalizedSignal(**base)


def _mgr(tmp_path: Path, *, entry_type: str = "limit") -> tuple[ExecutionManager, PaperBroker]:
    from signalpilot.config import load_config

    cfg = load_config(
        overrides={
            "mode": "paper",
            "signals": {"follow_api": True, "max_age_seconds": 300},
            "recovery": {"block_entries_until_reconciled": True},
            "risk": {"max_concurrent_positions": 10, "max_positions_per_symbol": 1, "max_portfolio_risk_pct": 2.0},
            "entry": {
                "type": entry_type,
                "max_slippage_pct": 0.15,
                "max_adverse_r": 0.10,
                "unfilled_timeout_seconds": 1800,
            },
            "safety": {"pre_trade_guard": True, "max_entry_deviation_pct": 1.0},
        }
    )
    conn = storage.connect(tmp_path / "limit_rest.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=0.15)
    broker.connect()
    broker.seed_market("LINK/USDT", amount_step=0.01, min_cost=1.0, price_step=0.001)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    return mgr, broker


def test_entry_archives_payload_for_late_fill_protection(tmp_path: Path) -> None:
    mgr, broker = _mgr(tmp_path / "payload")
    sig = _sig(id="payload-arch")
    broker.set_ticker("LINK/USDT", last=7.35, bid=7.34, ask=7.36)
    mgr.handle_signal_opened(sig)
    assert storage.latest_signal_payload(mgr.conn, sig.id) is not None


def test_limit_places_at_signal_entry_when_last_beyond_slippage(tmp_path: Path) -> None:
    mgr, broker = _mgr(tmp_path / "adverse")
    sig = _sig()
    # Short: last below entry = adverse vs entry (>0.15% slip), still inside stop.
    broker.set_ticker("LINK/USDT", last=7.30, bid=7.29, ask=7.31)
    result = mgr.handle_signal_opened(sig)
    assert result["ok"] is True, result
    entries = [o for o in storage.list_open_orders(mgr.conn) if str(o.get("leg") or "").startswith("entry")]
    if entries:
        assert float(entries[0]["price"]) == 7.414
    else:
        pos = storage.list_open_positions(mgr.conn)
        assert pos and float(pos[0]["entry_price"]) == 7.414


def test_limit_past_tp1_still_blocks(tmp_path: Path) -> None:
    mgr, broker = _mgr(tmp_path / "tp1")
    sig = _sig()
    broker.set_ticker("LINK/USDT", last=7.15, bid=7.14, ask=7.16)
    result = mgr.handle_signal_opened(sig)
    assert result["ok"] is False
    assert result["reason"].startswith("entry_past_tp1")


def test_market_still_requires_near_entry(tmp_path: Path) -> None:
    mgr, broker = _mgr(tmp_path / "mkt", entry_type="market")
    sig = _sig(id="mkt-far")
    # Short: last well below entry = adverse beyond 0.15% slip band.
    broker.set_ticker("LINK/USDT", last=7.30, bid=7.29, ask=7.31)
    result = mgr.handle_signal_opened(sig)
    assert result["ok"] is False
    assert result["reason"] == "price_not_near_entry_after_max_age"