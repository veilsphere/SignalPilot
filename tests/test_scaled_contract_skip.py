"""Manager permanent skip for KuCoin 1000× contracts."""

from __future__ import annotations

from pathlib import Path

import respx

from signalpilot.config import load_config
from signalpilot.execution.manager import ExecutionManager
from signalpilot.notify.trade_alerts import TradeAlerts
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage
from tests.test_kucoin_orders import _futures_adapter, _prime_market


@respx.mock
def test_handle_signal_opened_scaled_contract_skip(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "s.db")
    storage.init_schema(conn)
    ad = _futures_adapter()
    _prime_market(ad, "1000BONK/USDT", futures=True, multiplier=1.0, lot_size=1.0)

    ad.scaled_contract_for = None  # type: ignore[method-assign]
    cfg = load_config(
        overrides={
            "mode": "testnet",
            "data_dir": str(tmp_path / "data"),
            "exchange": {"name": "kucoin", "market_type": "usdt_swap", "use_native_kucoin": True},
            "recovery": {"block_entries_until_reconciled": False},
        }
    )
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.start()
    sent: list[str] = []
    mgr.trade_alerts = TradeAlerts(sent.append)
    sig = NormalizedSignal(
        id="b1",
        symbol="BONKUSDT",
        side="long",
        entry=0.01,
        sl=0.009,
        tps=[TakeProfitLevel(price=0.02)],
        status="open",
        raw={"id": "b1"},
    )
    out = mgr.handle_signal_opened(sig)
    assert out["ok"] is False
    assert str(out.get("reason", "")).startswith("unsupported_scaled_contract:")
    mgr.handle_signal_opened(sig)
    assert len(sent) <= 1
