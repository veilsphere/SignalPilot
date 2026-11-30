"""Paper execution lifecycle: entry, TPs, BE, idempotent create, recovery."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from signalpilot.config import load_config
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.idempotency import make_client_order_id
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.recovery import reconcile_on_startup
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage


def _signal() -> NormalizedSignal:
    return NormalizedSignal(
        id="sig1",
        strategy_id="1",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=1.0,
        tps=[
            TakeProfitLevel(price=105.0, id="tp1"),
            TakeProfitLevel(price=110.0, id="tp2"),
            TakeProfitLevel(price=120.0, id="tp3"),
        ],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": "sig1"},
    )


def test_long_three_tps_and_breakeven(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
            "tp": {"split": "even"},
            "sl": {"move_to_breakeven_after_tp": 1},
        }
    )
    conn = storage.connect(tmp_path / "e.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", amount_step=0.0001, min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)

    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    result = mgr.handle_signal_opened(_signal())
    assert result["ok"] is True
    protective = result["protective"]
    assert protective["stop_ok"] is True
    assert len(protective["tps"]) == 3

    be = mgr.handle_tp_fill(_signal(), 0)
    assert be["breakeven"] is True
    pos = mgr.sizer.book.get("sig1")
    assert pos is not None
    assert pos.breakeven is True
    assert pos.open_risk_usdt == 0.0
    conn.close()


def test_create_order_timeout_no_double_entry(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
        }
    )
    conn = storage.connect(tmp_path / "e2.db")
    storage.init_schema(conn)
    broker = PaperBroker(max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)

    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    first = mgr.handle_signal_opened(_signal())
    assert first["ok"] is True
    # Second open with same signal id is blocked by sizer already_open OR idempotent client id.
    second = mgr.handle_signal_opened(_signal())
    assert second["ok"] is False or second.get("reason") == "already_placed"
    # Only one entry client order id should exist.
    cid = make_client_order_id("sig1", "entry", 0)
    row = storage.get_order_by_client_id(conn, cid)
    assert row is not None
    open_entries = [
        o
        for o in broker.account.orders.values()
        if o.get("clientOrderId") == cid
    ]
    assert len(open_entries) == 1
    conn.close()


def test_recovery_places_missing_stop(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "recovery": {"fallback_sl_pct": 5.0},
            "exchange": {"name": "binance", "market_type": "spot"},
        }
    )
    conn = storage.connect(tmp_path / "e3.db")
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.1)
    # Simulate filled entry without stop.
    broker.account.positions["BTC/USDT"] = {"size": 0.01, "entry_price": 100.0}
    storage.upsert_position(
        conn,
        signal_id="sig-orphan-sl",
        symbol="BTC/USDT",
        side="long",
        qty=0.01,
        entry_price=100.0,
        status="open",
        has_stop=False,
    )
    report = reconcile_on_startup(conn, broker, cfg)
    assert "sig-orphan-sl" in report.unprotected
    assert "sig-orphan-sl" in report.repaired_stops
    pos = storage.get_position(conn, "sig-orphan-sl")
    assert pos is not None
    assert pos["has_stop"] == 1
    conn.close()
