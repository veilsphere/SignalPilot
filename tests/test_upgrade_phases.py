"""Integration tests for phases 1–6 upgrade work."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from signalpilot.config import AppConfig, Mode, load_config
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.kucoin import (
    KUCOIN_SPOT_URL,
    KuCoinAdapter,
    kucoin_sign,
)
from signalpilot.exchange.paper import PaperBroker
from signalpilot.exchange.shadow import BacktestBroker, ShadowExchangeWrapper
from signalpilot.execution.manager import ExecutionManager
from signalpilot.feedback.mtb import record_event
from signalpilot.regime.consumer import MarketRegimeConsumer
from signalpilot.risk.limits import RiskGuard
from signalpilot.secrets import Secrets
from signalpilot.signals.gateway import drain_queue, enqueue_signal, idempotency_key_for
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.webhook import verify_mtb_signature
from signalpilot.storage import db as storage


def _open_signal(sig_id: str = "dup1") -> NormalizedSignal:
    return NormalizedSignal(
        id=sig_id,
        symbol="BTC/USDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=0.1,
        tps=[TakeProfitLevel(price=105.0)],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": sig_id},
    )


def test_signal_queue_idempotent(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "q.db")
    storage.init_schema(conn)
    sig = _open_signal()
    a, _ = enqueue_signal(conn, sig)
    b, _ = enqueue_signal(conn, sig)
    assert a and not b
    seen: list[str] = []

    def handler(s: NormalizedSignal) -> None:
        seen.append(s.id)

    n = drain_queue(conn, handler)
    assert n == 1
    assert seen == ["dup1"]


def test_expired_signal_not_drained(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "q2.db")
    storage.init_schema(conn)
    sig = _open_signal("exp1")
    sig.expires_at = datetime.now(UTC) - timedelta(seconds=10)
    enqueue_signal(conn, sig)
    assert drain_queue(conn, lambda s: None) == 0


def test_webhook_invalid_signature() -> None:
    assert not verify_mtb_signature(
        raw_body=b"{}", header_value="t=1,v1=bad", signing_secret="secret", now=1.0
    )


def test_risk_portfolio_cap_blocks(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={"risk": {"max_portfolio_risk_pct": 0.01, "max_concurrent_positions": 5}}
    )
    conn = storage.connect(tmp_path / "r.db")
    storage.init_schema(conn)
    from signalpilot.risk.limits import OpenPosition, OpenRiskBook

    rb = OpenRiskBook()
    rb.add(
        OpenPosition(
            signal_id="x",
            strategy_id=None,
            initial_qty=1.0,
            remaining_qty=1.0,
            initial_risk_usdt=500.0,
        )
    )
    ok, reason = RiskGuard(conn, cfg.risk).can_open_new(
        open_positions=1, book=rb, new_risk_usdt=100.0, equity=1000.0
    )
    assert not ok and reason == "max_portfolio_risk_pct"


def test_risk_portfolio_cap_already_reserved_does_not_double_count(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={"risk": {"max_portfolio_risk_pct": 2.5, "max_concurrent_positions": 5}}
    )
    conn = storage.connect(tmp_path / "r2.db")
    storage.init_schema(conn)
    from signalpilot.risk.limits import OpenPosition, OpenRiskBook

    rb = OpenRiskBook()
    rb.add(
        OpenPosition(
            signal_id="fresh",
            strategy_id=None,
            initial_qty=1.0,
            remaining_qty=1.0,
            initial_risk_usdt=150.0,
        )
    )
    guard = RiskGuard(conn, cfg.risk)
    # 150 / 10000 = 1.5% already in the book; adding it again would be 3.0% > 2.5%.
    ok, reason = guard.can_open_new(
        open_positions=1,
        book=rb,
        new_risk_usdt=150.0,
        equity=10_000.0,
        already_reserved=True,
    )
    assert ok and reason is None
    ok, reason = guard.can_open_new(
        open_positions=1,
        book=rb,
        new_risk_usdt=150.0,
        equity=10_000.0,
        already_reserved=False,
    )
    assert not ok and reason == "max_portfolio_risk_pct"


def test_kucoin_sign_contract() -> None:
    sig = kucoin_sign(
        "secret",
        timestamp="1700000000000",
        method="GET",
        endpoint="/api/v1/accounts?type=trade",
        body="",
    )
    assert isinstance(sig, str) and len(sig) > 10


@respx.mock
def test_kucoin_native_load_markets() -> None:
    respx.get(f"{KUCOIN_SPOT_URL}/api/v2/symbols").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": [
                    {
                        "symbol": "BTC-USDT",
                        "baseCurrency": "BTC",
                        "quoteCurrency": "USDT",
                        "enableTrading": True,
                        "baseMinSize": "0.0001",
                        "quoteMinSize": "10",
                        "baseIncrement": "0.0001",
                    }
                ],
            },
        )
    )
    adapter = KuCoinAdapter(
        api_key="k",
        api_secret="s",
        passphrase="p",
        mode="live",
        market_type="spot",
    )
    adapter.connect()
    markets = adapter.load_markets()
    assert "BTC/USDT" in markets


def test_factory_native_kucoin_flag() -> None:
    cfg = AppConfig(
        mode=Mode.testnet,
        exchange={"name": "kucoin", "use_native_kucoin": True, "market_type": "spot"},
    )
    adapter = create_adapter(
        cfg,
        Secrets(
            exchange_api_key="k",
            exchange_api_secret="s",
            exchange_passphrase="p",
        ),
    )
    assert isinstance(adapter, KuCoinAdapter)


def test_shadow_blocks_create_order() -> None:
    inner = PaperBroker()
    inner.connect()
    shadow = ShadowExchangeWrapper(inner)
    with pytest.raises(Exception):  # noqa: B017
        shadow.create_order("BTC/USDT", "buy", "market", 0.01)


def test_backtest_no_lookahead() -> None:
    bt = BacktestBroker(underlying_venue="kucoin")
    bt.connect()
    with pytest.raises(Exception):  # noqa: B017
        bt.create_order("BTC/USDT", "buy", "limit", 0.01, price=None)


def test_emergency_blocks_entries(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "e.db")
    storage.init_schema(conn)
    eng = EmergencyEngine(conn)
    eng.trigger(EmergencyLevel.level_1, reason="test")
    assert not eng.allows_new_entries()


def test_regime_crisis_blocks(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "rg.db")
    storage.init_schema(conn)
    consumer = MarketRegimeConsumer(conn)
    consumer.ingest(
        {
            "state": "CRISIS",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
    )
    assert not consumer.allows_new_entries()


def test_emergency_cancel_entries_not_protective(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "em.db")
    storage.init_schema(conn)
    eng = EmergencyEngine(conn)
    eng.trigger(EmergencyLevel.level_2, reason="test")
    assert eng.should_cancel_pending_entries_only()
    assert not eng.should_reduce_positions()


def test_execution_blocked_until_reconcile(tmp_path: Path) -> None:
    cfg = load_config(
        overrides={"recovery": {"block_entries_until_reconciled": True}, "mode": "paper"}
    )
    conn = storage.connect(tmp_path / "m.db")
    storage.init_schema(conn)
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=100.0)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.start()
    r = mgr.handle_signal_opened(_open_signal())
    assert r["ok"] is False and r["reason"] == "awaiting_reconcile"


def test_feedback_outbox(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "f.db")
    storage.init_schema(conn)
    rid = record_event(conn, "SIGNAL_RECEIVED", {"signal_id": "s1"})
    assert rid >= 1
    pending = storage.list_pending_feedback(conn)
    assert len(pending) == 1


def test_webhook_replay_store(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "w.db")
    storage.init_schema(conn)
    assert storage.record_webhook_delivery(conn, "d1")
    assert not storage.record_webhook_delivery(conn, "d1")


def test_idempotency_key_stable() -> None:
    s = _open_signal()
    assert idempotency_key_for(s) == idempotency_key_for(s)
