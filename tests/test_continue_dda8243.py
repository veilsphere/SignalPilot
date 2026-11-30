"""Post-dda8243 priority gaps: telegram poll, regime feed, replay, transitions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from signalpilot.backtest.replay import replay_signals
from signalpilot.config import load_config
from signalpilot.execution.reconcile_unknown import reconcile_unknown_orders
from signalpilot.execution.states import SignalState
from signalpilot.execution.transition import transition_signal
from signalpilot.exchange.kucoin_ws import KuCoinPrivateWs
from signalpilot.exchange.paper import PaperBroker
from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.telegram_poll import TelegramPollService
from signalpilot.regime.mtb_feed import poll_mtb_regime
from signalpilot.risk.portfolio_registry import PortfolioRiskRegistry
from signalpilot.signals.client import MtbClient
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage


class _MockTransport(httpx.MockTransport):
    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self._routes = routes
        super().__init__(self._dispatch)

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for key, resp in self._routes.items():
            if path == key or path.endswith(key):
                return resp
        return httpx.Response(404, json={"detail": "not found"})


def test_telegram_poll_handles_command(tmp_path: Path) -> None:
    chat_id = 42
    transport = _MockTransport(
        {
            "/bot123/getUpdates": httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1,
                            "message": {"text": "/status", "chat": {"id": chat_id}},
                        }
                    ],
                },
            ),
            "/bot123/sendMessage": httpx.Response(200, json={"ok": True}),
        }
    )
    from signalpilot.config import ProcessState
    from signalpilot.execution.manager import ExecutionManager

    cfg = load_config(overrides={"mode": "paper"})
    conn = storage.connect(tmp_path / "tg.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, PaperBroker(), conn)
    mgr.start()
    from signalpilot.notify.telegram_bridge import context_from_db, execution_control_for

    notifier = TelegramNotifier(
        token="123",
        allowed_chat_ids=[chat_id],
        context_provider=lambda: context_from_db(
            conn, mode="paper", state=mgr.state.value
        ),
        execution_control=execution_control_for(mgr),
    )
    svc = TelegramPollService(token="123", notifier=notifier, transport=transport)
    assert svc.poll_once() == 1
    svc.close()
    conn.close()


def test_mtb_regime_feed_ingests(tmp_path: Path) -> None:
    transport = _MockTransport(
        {
            "/ext/market-regime": httpx.Response(
                200,
                json={
                    "data": {
                        "state": "CAUTION",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                    }
                },
            )
        }
    )
    client = MtbClient(transport=transport, api_key="k")
    conn = storage.connect(tmp_path / "reg.db")
    storage.init_schema(conn)
    assert poll_mtb_regime(conn, client)
    regime = storage.load_market_regime(conn)
    assert regime.state == "CAUTION"
    client.close()
    conn.close()


def test_poller_poll_regime_called(tmp_path: Path) -> None:
    transport = _MockTransport(
        {
            "/ext/signals": httpx.Response(
                200,
                json={"data": [], "has_more": False, "server_time": "2026-01-01T00:00:00Z"},
            ),
            "/ext/market-regime": httpx.Response(
                200,
                json={"data": {"state": "NORMAL"}},
            ),
        }
    )
    client = MtbClient(transport=transport, api_key="k")
    conn = storage.connect(tmp_path / "p.db")
    storage.init_schema(conn)
    cfg = load_config()
    poller = SignalPoller(client, conn, cfg, poll_regime=True)
    poller.poll_once(only_open=True, limit=10)
    assert storage.load_market_regime(conn).state == "NORMAL"
    client.close()
    conn.close()


def test_replay_signals_paper(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "entry": {"type": "market", "max_slippage_pct": 1.0},
        }
    )
    conn = storage.connect(tmp_path / "rb.db")
    storage.init_schema(conn)
    sig = NormalizedSignal(
        id="r1",
        symbol="BTC/USDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=1.0,
        tps=[TakeProfitLevel(price=105.0)],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": "r1"},
    )
    summary = replay_signals(cfg, conn, [sig])
    assert summary.opened == 1
    conn.close()


def test_invalid_signal_transition_audited(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "st.db")
    storage.init_schema(conn)
    transition_signal(
        conn, signal_id="s", from_state=SignalState.queued.value, to_state=SignalState.received
    )
    cur = conn.execute(
        "SELECT action FROM risk_audit WHERE action='invalid_signal_transition'"
    )
    assert cur.fetchone() is not None
    conn.close()


def test_unknown_cleared_audit(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "u.db")
    storage.init_schema(conn)
    storage.upsert_order(
        conn,
        client_order_id="c1",
        exchange_order_id=None,
        signal_id="s",
        leg="entry",
        symbol="BTC/USDT",
        side="buy",
        status="unknown",
        qty=1.0,
        filled=0.0,
        price=100.0,
    )

    class _Ad:
        def supports_client_order_id(self) -> bool:
            return True

        def fetch_order(self, oid: str, sym: str | None, *, client_order_id: str | None) -> dict:
            return {"id": "ex", "status": "canceled", "filled": 0.0}

    reconcile_unknown_orders(conn, _Ad())
    cur = conn.execute("SELECT action FROM risk_audit WHERE action='unknown_cleared'")
    assert cur.fetchone() is not None
    conn.close()


@respx.mock
def test_kucoin_ws_clears_dedupe_on_reconnect() -> None:
    respx.post("https://api.kucoin.com/api/v1/bullet-private").mock(
        return_value=httpx.Response(
            200,
            json={"code": "200000", "data": {"token": "t", "instanceServers": []}},
        )
    )
    ws = KuCoinPrivateWs(
        base_url="https://api.kucoin.com",
        http_client=httpx.Client(),
        auth_headers_factory=lambda: {"KC-API-KEY": "k"},
    )
    ws._seen.add("stale")
    ws.connect_via_bullet()
    assert ws._seen == set()
    ws._http.close()


def test_portfolio_registry_cap(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "pc.db")
    storage.init_schema(conn)
    storage.upsert_position(
        conn,
        signal_id="a",
        symbol="BTC/USDT",
        side="long",
        qty=2.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    reg = PortfolioRiskRegistry()
    reg.refresh(conn, venue="binance")
    assert reg.exceeds_notional_cap(100.0)
    assert not reg.exceeds_notional_cap(500.0)
    conn.close()