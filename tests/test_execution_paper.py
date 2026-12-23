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


def _signal(*, multi_tp: bool = False) -> NormalizedSignal:
    tps = [
        TakeProfitLevel(price=105.0, id="tp1", portion=1.0 / 3, active=True),
        TakeProfitLevel(price=110.0, id="tp2", portion=1.0 / 3, active=True),
        TakeProfitLevel(price=120.0, id="tp3", portion=1.0 / 3, active=True),
    ]
    raw: dict = {
        "id": "sig1",
        "tps": [
            {
                "id": t.id,
                "price": t.price,
                "portion": t.portion,
                "active": t.active,
            }
            for t in tps
        ],
    }
    mode = None
    if multi_tp:
        mode = "ladder"
        raw["tp_management_mode"] = mode
    else:
        # Production / mode-absent: TP1 @ 100%.
        tps = [
            TakeProfitLevel(price=105.0, id="tp1"),
            TakeProfitLevel(price=110.0, id="tp2"),
        ]
        raw = {"id": "sig1"}
    return NormalizedSignal(
        id="sig1",
        strategy_id="1",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=1.0,
        tps=tps,
        tp_management_mode=mode,
        status="open",
        created_at=datetime.now(UTC),
        raw=raw,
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
    sig = _signal(multi_tp=True)
    result = mgr.handle_signal_opened(sig)
    assert result["ok"] is True
    protective = result["protective"]
    assert protective["stop_ok"] is True
    assert len(protective["tps"]) == 3

    be = mgr.handle_tp_fill(sig, 0)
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
    # Second open with same signal id is idempotent (already in the book or client id).
    second = mgr.handle_signal_opened(_signal())
    assert second.get("reason") in ("already_placed", "already_open")
    assert not (second["ok"] is True and second.get("reason") not in ("already_placed", "already_open"))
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


def test_portfolio_cap_does_not_double_count_just_sized_risk(tmp_path: Path) -> None:
    """A 1.5% first entry must pass a 2.5% portfolio cap.

    plan_entry already books the new risk; adding it again in can_open_new
    would look like 3.0% and wrongly reject with max_portfolio_risk_pct.
    """
    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
            "risk": {"max_portfolio_risk_pct": 2.5, "max_concurrent_positions": 5},
        }
    )
    conn = storage.connect(tmp_path / "cap.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", amount_step=0.0001, min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)

    storage.upsert_processed(
        conn, signal_id="sig15", status="open", raw_hash="hash15", skip_reason=None
    )
    storage.enqueue_signal(
        conn,
        signal_id="sig15",
        idempotency_key="sig15:hash15",
        payload_json="{}",
    )
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    sig = NormalizedSignal(
        id="sig15",
        strategy_id="147",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=1.5,
        tps=[TakeProfitLevel(price=105.0, id="tp1")],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": "sig15"},
    )
    result = mgr.handle_signal_opened(sig)
    assert result["ok"] is True, result
    assert mgr.sizer.book.get("sig15") is not None
    row = conn.execute(
        "SELECT status FROM signal_queue WHERE signal_id = ?", ("sig15",)
    ).fetchone()
    assert row is not None and row["status"] == "done"
    processed = storage.get_processed(conn, "sig15")
    assert processed is not None and processed.skip_reason is None
    conn.close()


def test_portfolio_cap_still_blocks_when_total_would_exceed(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
            "risk": {
                "max_portfolio_risk_pct": 2.5,
                "max_concurrent_positions": 5,
                "max_positions_per_symbol": 2,
            },
            # UI sizing.risk_pct is a hard per-trade ceiling (default 1.0). Raise it
            # so the 1.5% signals in this case are not clamped before the 2.5% cap.
            "sizing": {"risk_pct": 2.0},
        }
    )
    conn = storage.connect(tmp_path / "cap2.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", amount_step=0.0001, min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)

    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()

    # Seed an already-open 1.5% risk position in the book (no live fill, so
    # equity/drawdown kill-switch is not tripped). A second 1.5% entry would
    # be 3.0% vs the 2.5% portfolio cap.
    from signalpilot.risk.limits import OpenPosition

    mgr.sizer.book.add(
        OpenPosition(
            signal_id="a",
            strategy_id="147",
            initial_qty=30.0,
            remaining_qty=30.0,
            initial_risk_usdt=150.0,
        )
    )

    def _sig(sid: str) -> NormalizedSignal:
        return NormalizedSignal(
            id=sid,
            strategy_id="147",
            symbol="BTCUSDT",
            side="long",
            entry=100.0,
            sl=95.0,
            initial_sl=95.0,
            account_risk_pct=1.5,
            tps=[TakeProfitLevel(price=105.0, id="tp1")],
            status="open",
            created_at=datetime.now(UTC),
            raw={"id": sid},
        )

    storage.upsert_processed(
        conn, signal_id="b", status="open", raw_hash="hash-b", skip_reason=None
    )
    storage.enqueue_signal(
        conn,
        signal_id="b",
        idempotency_key="b:hash-b",
        payload_json="{}",
    )
    second = mgr.handle_signal_opened(_sig("b"))
    assert second["ok"] is False
    assert second.get("reason") == "max_portfolio_risk_pct"
    assert mgr.sizer.book.get("b") is None
    row = conn.execute(
        "SELECT status FROM signal_queue WHERE signal_id = ?", ("b",)
    ).fetchone()
    assert row is not None and row["status"] == "rejected"
    processed = storage.get_processed(conn, "b")
    assert processed is not None
    assert processed.skip_reason == "max_portfolio_risk_pct"
    assert storage.should_skip_unchanged(conn, "b", "hash-b") == "max_portfolio_risk_pct"
    conn.close()
