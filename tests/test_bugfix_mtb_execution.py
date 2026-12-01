"""Focused tests for mtb-execution-engine bugfix batch."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any
import httpx
import pytest
from fastapi.testclient import TestClient

from signalpilot.config import AppConfig, Mode, SignalsFilterConfig
from signalpilot.execution.manager import ExecutionManager
from signalpilot.exchange.paper import PaperBroker
from signalpilot.gui.account_feed import classify_outcome
from signalpilot.gui.app import create_app
from signalpilot.gui.orders_view import is_leftover_row, live_open_orders
from signalpilot.risk.sizing import PositionSizer
from signalpilot.signals.client import MtbClient
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage
from tests.gui_login_helpers import ensure_gui_password_and_login
from tests.test_risk_sizing import CFG, EQUITY, S, sig


def test_sizing_logs_binding_total_cap_not_env_default(caplog: pytest.LogCaptureFixture) -> None:
    p = PositionSizer(config=CFG, settings=S(max_total_open_risk_pct=6.0))
    with caplog.at_level(logging.INFO, logger="signalpilot.risk.sizing"):
        p.plan_entry(sig(account_risk_pct=0.5), equity=EQUITY, max_portfolio_risk_pct=2.0)
    assert "cap_pct=2.00" in caplog.text
    assert "cap_pct=6.00" not in caplog.text


def test_entry_without_position_is_not_leftover() -> None:
    row = {"status": "open", "leg": "entry", "signal_id": "s1"}
    assert not is_leftover_row(row, None)


def test_live_open_orders_excludes_leftover_protective(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "o.db")
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="sl-left",
        exchange_order_id="ex1",
        signal_id="sig1",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=1.0,
    )
    storage.upsert_position(
        conn,
        signal_id="sig1",
        symbol="BTC/USDT",
        side="long",
        qty=0.0,
        entry_price=1.0,
        status="closed",
        has_stop=False,
    )
    assert len(storage.list_open_orders(conn)) == 1
    assert len(live_open_orders(conn)) == 0
    conn.close()


def test_signal_outcome_tie_prefers_closed_entry_over_open_sl(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    ts = "2025-01-01T12:00:00+00:00"
    conn.execute(
        "INSERT INTO processed_signals (id, last_status, first_seen_at, last_seen_at) "
        "VALUES ('sig-tie', 'closed', ?, ?)",
        (ts, ts),
    )
    storage.upsert_position(
        conn,
        signal_id="sig-tie",
        symbol="BTC/USDT",
        side="long",
        qty=0.0,
        entry_price=1.0,
        status="closed",
        has_stop=False,
    )
    storage.upsert_order(
        conn,
        client_order_id="ent-a",
        exchange_order_id="e1",
        signal_id="sig-tie",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="closed",
        qty=1.0,
        filled=1.0,
        price=1.0,
    )
    conn.execute("UPDATE orders SET updated_at = ? WHERE client_order_id = 'ent-a'", (ts,))
    storage.upsert_order(
        conn,
        client_order_id="sl-b",
        exchange_order_id="e2",
        signal_id="sig-tie",
        leg="sl",
        symbol="BTC/USDT",
        side="sell",
        status="open",
        qty=1.0,
        filled=0.0,
        price=0.9,
    )
    conn.execute("UPDATE orders SET updated_at = ? WHERE client_order_id = 'sl-b'", (ts,))
    conn.commit()
    rows = storage.fetch_signal_feed_rows(conn, limit=5)
    assert len(rows) == 1
    outcome, _ = classify_outcome(rows[0])
    assert outcome == "closed"
    counts = storage.count_signal_feed_outcomes(conn)
    assert counts.get("entered", 0) == 0
    assert counts.get("closed", 0) == 1


class _TimeoutTransport(httpx.BaseTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")


def test_mtb_watch_survives_read_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("signalpilot.signals.poller.time.sleep", lambda _s: None)
    client = MtbClient(transport=_TimeoutTransport(), api_key="k")
    conn = storage.connect(":memory:")
    poller = SignalPoller(
        client,
        conn,
        SignalsFilterConfig(poll_interval_seconds=5),
        on_event=lambda _e: None,
        poll_regime=False,
    )
    poller.watch(once=False, stop_after=2)
    client.close()


def test_place_protective_one_lot_three_tps(tmp_path: Path) -> None:
    db = tmp_path / "p.db"
    conn = storage.connect(db)
    storage.init_schema(conn)
    cfg = AppConfig(mode=Mode.paper)
    broker = PaperBroker()
    broker.seed_market(
        "ZEC/USDT",
        price_step=0.01,
        amount_step=1.0,
        min_amount=1.0,
    )
    mgr = ExecutionManager(cfg, broker, conn)
    signal = NormalizedSignal(
        id="zec1",
        symbol="ZEC/USDT",
        side="long",
        sl=90.0,
        tps=[
            TakeProfitLevel(price=100.0),
            TakeProfitLevel(price=110.0),
            TakeProfitLevel(price=120.0),
        ],
    )
    result = mgr._place_protective(signal, "ZEC/USDT", 1.0, 95.0)
    assert result.get("stop_ok")
    assert len(result.get("tps") or []) == 1


def test_control_kill_honest_when_worker_stays_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    from signalpilot.gui.botctl import BotStatus

    class FakeCtl:
        def __init__(self, data_dir: Path) -> None:
            self.data_dir = data_dir

        def stop(self, *a: Any, **k: Any) -> BotStatus:
            return BotStatus(running=True, pid=42)

        def status(self) -> BotStatus:
            return BotStatus(running=True, pid=42)

        def read_log_tail(self, **k: Any) -> str:
            return ""

    monkeypatch.setattr("signalpilot.gui.routes.BotController", FakeCtl)
    app = create_app(
        host="127.0.0.1",
        root=tmp_path,
        config_path=tmp_path / "configs" / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
    )
    db = tmp_path / "data" / "signalpilot.db"
    conn = storage.connect(db)
    storage.init_schema(conn)
    conn.close()
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, tmp_path / "data")
        page = client.get("/")
        import re

        m = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
        assert m
        r = client.post("/control/kill", data={"csrf_token": m.group(1)}, follow_redirects=False)
    assert r.status_code == 303
    assert "error=kill_stop_failed" in r.headers["location"]
    assert "flash=killed" not in r.headers["location"]