"""Trade alert notifier (dedupe, no raise)."""

from __future__ import annotations

from pathlib import Path

import pytest

from signalpilot.config import load_config
from signalpilot.execution.manager import ExecutionManager
from signalpilot.notify.trade_alerts import TradeAlerts
from signalpilot.storage import db as storage


class FakeAdapter:
    def supports_client_order_id(self) -> bool:
        return False


def test_trade_alerts_dedupe_and_kinds() -> None:
    sent: list[str] = []
    alerts = TradeAlerts(sent.append)
    alerts.entry_filled(signal_id="s1", symbol="BTC/USDT", side="long", qty=1.0, price=100.0)
    alerts.entry_filled(signal_id="s1", symbol="BTC/USDT", side="long", qty=1.0, price=100.0)
    alerts.tp_hit(
        signal_id="s1",
        symbol="BTC/USDT",
        tp_index=1,
        closed_qty=0.5,
        remaining_qty=0.5,
        price=105.0,
    )
    alerts.sl_hit(signal_id="s1", symbol="BTC/USDT", side="long", qty=1.0, price=95.0)
    alerts.position_closed(signal_id="s1", symbol="BTC/USDT", side="long", reason="tp1")
    assert len(sent) == 4
    assert all("s1" in m for m in sent)


def test_trade_alerts_raising_notify_does_not_break_execution() -> None:
    def boom(_: str) -> None:
        raise RuntimeError("telegram down")

    alerts = TradeAlerts(boom)
    alerts.entry_filled(signal_id="x", symbol="X", side="long", qty=1, price=1)


def test_manager_entry_fill_alert_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "mode": "paper",
            "data_dir": str(tmp_path / "data"),
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, FakeAdapter(), conn)
    sent: list[str] = []
    mgr.trade_alerts = TradeAlerts(sent.append)
    mgr._trade_alert_entry_filled("s1", "BTC/USDT", "long", 1.0, 100.0)
    mgr._trade_alert_entry_filled("s1", "BTC/USDT", "long", 1.0, 100.0)
    assert len(sent) == 1
