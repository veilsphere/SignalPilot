"""vNext REDUCE and MOVE_STOP on paper."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from signalpilot.config import load_config
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.vnext import dispatch_vnext
from signalpilot.storage import db as storage


def _long_opened(tmp_path: Path) -> tuple:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "recovery": {"block_entries_until_reconciled": False},
            "entry": {"type": "market", "max_slippage_pct": 1.0},
        }
    )
    conn = storage.connect(tmp_path / "vx.db")
    storage.init_schema(conn)
    broker = PaperBroker(starting_balance_usdt=10_000.0, max_slippage_pct=1.0)
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.0, ask=101.0)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.mark_reconciled()
    mgr.start()
    sig = NormalizedSignal(
        id="sigR",
        symbol="BTC/USDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=0.5,
        tps=[TakeProfitLevel(price=105.0)],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": "sigR"},
    )
    r = mgr.handle_signal_opened(sig)
    assert r["ok"]
    return conn, mgr


def test_vnext_reduce_partial(tmp_path: Path) -> None:
    conn, mgr = _long_opened(tmp_path)
    raw = {"action": "REDUCE", "reduce_pct": 50, "signal": {"id": "sigR", "sl": 96.0}}
    out = dispatch_vnext(conn, raw, mgr)
    assert out["ok"]
    pos = storage.get_position(conn, "sigR")
    assert pos and float(pos["qty"]) > 0
    conn.close()


def test_vnext_move_stop(tmp_path: Path) -> None:
    conn, mgr = _long_opened(tmp_path)
    raw = {"action": "MOVE_STOP", "signal": {"id": "sigR", "sl": 97.0, "side": "long"}}
    out = dispatch_vnext(conn, raw, mgr)
    assert out.get("ok") or out.get("reason") == "sl_placement_failed"
    conn.close()
