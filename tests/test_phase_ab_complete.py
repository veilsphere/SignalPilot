"""Phase A completion + Phase B regressions after 924155f."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from signalpilot.config import AppConfig, Mode, load_config
from signalpilot.exchange.capabilities import SUPPORTED_VENUES
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.kucoin_ws import KuCoinPrivateWs
from signalpilot.exchange.paper import PaperBroker
from signalpilot.exchange.shadow import BacktestBroker, ShadowExchangeWrapper
from signalpilot.execution.states import PositionState
from signalpilot.execution.transition import transition_position
from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry
from signalpilot.secrets import Secrets
from signalpilot.storage import db as storage


@pytest.mark.parametrize("venue", SUPPORTED_VENUES)
def test_paper_factory_never_live_adapter(venue: str) -> None:
    cfg = load_config(overrides={"mode": "paper", "exchange": {"name": venue}})
    ad = create_adapter(cfg, Secrets())
    assert isinstance(ad, PaperBroker)


@pytest.mark.parametrize("venue", SUPPORTED_VENUES)
def test_backtest_factory_never_live_adapter(venue: str) -> None:
    cfg = load_config(overrides={"mode": "backtest", "exchange": {"name": venue}})
    ad = create_adapter(cfg, Secrets())
    assert isinstance(ad, BacktestBroker)


def test_l3_reduction_skipped_without_auto_apply(tmp_path: Path) -> None:
    from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel

    conn = storage.connect(tmp_path / "l3.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="s",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    eng = EmergencyEngine(conn)
    eng.trigger(EmergencyLevel.level_3, reason="t")
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=100.0)
    out = eng.apply_actions(broker, auto_apply_l3=False)
    assert out.get("l3_skipped") is True
    assert "reduced_signals" not in out
    assert len(storage.list_open_positions(conn)) == 1
    conn.close()


def test_l3_reduction_runs_when_auto_apply(tmp_path: Path) -> None:
    from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel

    conn = storage.connect(tmp_path / "l3y.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="s",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    eng = EmergencyEngine(conn)
    eng.trigger(EmergencyLevel.level_3, reason="t")
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT", min_cost=1.0)
    broker.set_ticker("BTC/USDT", last=100.0)
    broker.account.positions["BTC/USDT"] = {"size": 1.0, "entry_price": 100.0}
    out = eng.apply_actions(broker, auto_apply_l3=True, market_type="spot")
    assert out.get("reduced_signals")
    conn.close()


def test_kucoin_ws_normalize_order_event() -> None:
    msg = {"data": {"clientOid": "c1", "orderId": "9", "status": "done", "symbol": "BTC-USDT"}}
    norm = KuCoinPrivateWs.normalize_order_event(msg)
    assert norm is not None
    assert norm["clientOrderId"] == "c1"


def test_portfolio_registry_refresh_labels(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "pr.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="a",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=50.0,
        status="open",
        has_stop=True,
    )
    reg = PortfolioRiskRegistry()
    reg.refresh_labels(conn, ["binance", "kucoin"])
    assert reg.total_notional_usdt() == pytest.approx(100.0)
    conn.close()


def test_invalid_position_transition_audited(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "pt.db")
    storage.init_schema(conn)
    transition_position(
        conn,
        signal_id="s",
        from_state=PositionState.closed.value,
        to_state=PositionState.open,
    )
    cur = conn.execute("SELECT action FROM risk_audit WHERE action='invalid_position_transition'")
    assert cur.fetchone() is not None
    conn.close()


def test_backtest_and_shadow_adapters_never_network() -> None:
    cfg_bt = AppConfig(mode=Mode.backtest)
    assert isinstance(create_adapter(cfg_bt, Secrets()), BacktestBroker)
    _cfg_sh = load_config(
        overrides={"mode": "shadow", "exchange": {"name": "binance"}},
    )
    inner = MagicMock(venue="binance")
    wrapped = ShadowExchangeWrapper(inner)
    with pytest.raises(Exception):  # noqa: B017
        wrapped.create_order("BTC/USDT", "buy", "market", 1.0)


def test_system_routes_smoke(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from signalpilot.gui.app import create_app

    root = tmp_path / "gui"
    (root / "configs").mkdir(parents=True)
    (root / "data").mkdir()
    app = create_app(
        host="127.0.0.1",
        root=root,
        config_path=root / "configs" / "local.yaml",
        env_path=root / ".env",
        data_dir=root / "data",
        default_lang="en",
    )
    from tests.gui_login_helpers import ensure_gui_password_and_login

    client = TestClient(app)
    ensure_gui_password_and_login(client, root / "data")
    for path in ("/system/unknown", "/system/transitions", "/system/queue"):
        r = client.get(path)
        assert r.status_code == 200
