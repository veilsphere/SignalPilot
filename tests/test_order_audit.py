"""Durable order events, venue error parsing, and KuCoin pressure guards."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from signalpilot.exchange.adapter import ExchangeError
from signalpilot.exchange.kucoin import KUCOIN_FUTURES_URL, KUCOIN_SPOT_URL, KuCoinAdapter
from signalpilot.exchange.venue_error import (
    build_exchange_error,
    parse_from_text,
    parse_http_error,
)
from signalpilot.execution.idempotency import make_client_order_id
from signalpilot.execution.manager import ExecutionManager
from signalpilot.config import ProcessState
from signalpilot.execution.order_audit import (
    latest_order_event_for_client,
    list_order_events_for_client,
    record_order_event,
)
from signalpilot.execution.venue_reject import is_definite_venue_reject
from signalpilot.gui.orders_view import reason_keys
from signalpilot.storage import db as storage
from signalpilot.config import AppConfig, Mode
from signalpilot.exchange.paper import PaperBroker
from signalpilot.signals.models import NormalizedSignal


def test_venue_error_parses_api_code_and_definite_reject() -> None:
    info = parse_from_text("KuCoin API 400100: Order size increment invalid")
    assert info.official_code == "400100"
    assert info.is_definite_reject is True
    exc = build_exchange_error(info)
    assert str(exc) == "KuCoin API 400100: Order size increment invalid"
    assert is_definite_venue_reject(exc)


def test_http_404_not_definite_reject() -> None:
    info = parse_http_error(404, '{"code":"404"}')
    assert info.is_definite_reject is False
    assert is_definite_venue_reject(build_exchange_error(info)) is False


def test_record_order_event_redacts_secrets(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "data.db")
    record_order_event(
        conn,
        venue="kucoin",
        intent="place",
        outcome="failure",
        client_order_id="cid1",
        detail="KC-API-SIGN=abcsecret KC-API-KEY=superkey",
    )
    row = latest_order_event_for_client(conn, "cid1")
    assert row is not None
    text = json.dumps(row)
    assert "abcsecret" not in text
    assert "superkey" not in text
    assert "***REDACTED***" in text


def test_reason_keys_prefers_kucoin_code_event() -> None:
    row = {"status": "rejected", "signal_id": "s1"}
    ev = {"venue_code": "200004", "venue_message": "Balance insufficient"}
    key, vars_ = reason_keys(row, detail=None, is_leftover=False, exchange_event=ev)
    assert key == "order_explain_kucoin_code"
    assert vars_["code"] == "200004"


@respx.mock
def test_kucoin_429_honors_retry_after(tmp_path: Path) -> None:
    calls = {"n": 0}

    timestamps: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        timestamps.append(str(request.headers.get("KC-API-TIMESTAMP") or ""))
        if calls["n"] == 1:
            return httpx.Response(
                429,
                text='{"code":"429000"}',
                headers={"Retry-After": "1", "gw-request-id": "rid-429"},
            )
        return httpx.Response(
            200,
            json={"code": "200000", "data": [{"currency": "USDT", "available": "10"}]},
        )

    respx.get(f"{KUCOIN_SPOT_URL}/api/v1/accounts").mock(side_effect=handler)
    ad = KuCoinAdapter(
        api_key="k",
        api_secret="s",
        passphrase="p",
        mode="live",
        market_type="spot",
    )
    ad.connect()
    assert ad.fetch_balance_quote("USDT") == pytest.approx(10.0)
    assert calls["n"] == 2
    assert len(timestamps) == 2
    assert timestamps[0] and timestamps[1]
    assert timestamps[0] != timestamps[1]


@respx.mock
def test_definite_reject_skips_client_oid_fetch_reconcile(tmp_path: Path) -> None:
    respx.post(f"{KUCOIN_SPOT_URL}/api/v1/orders").mock(
        return_value=httpx.Response(
            200,
            json={"code": "400100", "msg": "Order size increment invalid"},
        )
    )
    fetch_hits = {"n": 0}

    def _fetch(_request: httpx.Request) -> httpx.Response:
        fetch_hits["n"] += 1
        return httpx.Response(404)

    respx.get(url__regex=rf"{KUCOIN_SPOT_URL}/api/v1/order/.*").mock(side_effect=_fetch)

    conn = storage.connect(tmp_path / "orders.db")
    cfg = AppConfig(mode=Mode.paper)
    cfg.exchange.name = "kucoin"
    cfg.exchange.use_native_kucoin = True

    class _RejectAdapter(KuCoinAdapter):
        def create_order(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise ExchangeError("KuCoin API 400100: Order size increment invalid")

        def supports_client_order_id(self) -> bool:
            return True

        def fetch_order(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            fetch_hits["n"] += 1
            return None

        def fetch_balance_quote(self, quote: str = "USDT") -> float:
            return 1000.0

        def fetch_available_quote(self, quote: str = "USDT") -> float:
            return 1000.0

        def set_leverage_and_margin(self, *args, **kwargs) -> None:
            return None

        def load_markets(self):  # type: ignore[no-untyped-def]
            return {}

        def fetch_ticker(self, symbol: str):  # type: ignore[no-untyped-def]
            return {"last": 100.0}

    ad = _RejectAdapter(
        api_key="k", api_secret="s", passphrase="p", mode="live", market_type="spot"
    )
    mgr = ExecutionManager(cfg, ad, conn)
    mgr.state = ProcessState.running
    mgr.reconciled = True
    sig = NormalizedSignal(
        id="sig-audit-1",
        symbol="BTC/USDT",
        side="long",
        sl=95.0,
        entry=100.0,
        tps=[],
    )
    out = mgr.handle_signal_opened(sig)
    assert out["ok"] is False
    assert fetch_hits["n"] == 0
    cid = make_client_order_id(sig.id, "entry", 0)
    ev = latest_order_event_for_client(conn, cid)
    assert ev is not None
    assert ev["outcome"] in ("rejected", "failure")


@respx.mock
def test_account_overview_coalesced_within_ttl() -> None:
    hits = {"n": 0}

    def _ov(_request: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        return httpx.Response(
            200,
            json={
                "code": "200000",
                "data": {"accountEquity": "100", "availableBalance": "40"},
            },
        )

    respx.get(f"{KUCOIN_FUTURES_URL}/api/v2/position/getPositionMode").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"positionMode": 0}})
    )
    respx.get(f"{KUCOIN_FUTURES_URL}/api/v1/account-overview").mock(side_effect=_ov)
    ad = KuCoinAdapter(
        api_key="k",
        api_secret="s",
        passphrase="p",
        mode="live",
        market_type="usdt_swap",
    )
    ad.connect()
    assert ad.fetch_balance_quote("USDT") == pytest.approx(100.0)
    assert ad.fetch_available_quote("USDT") == pytest.approx(40.0)
    assert hits["n"] == 1


@respx.mock
def test_leverage_cache_skips_repeat_posts() -> None:
    margin_hits = {"n": 0}

    respx.get(f"{KUCOIN_FUTURES_URL}/api/v2/position/getPositionMode").mock(
        return_value=httpx.Response(200, json={"code": "200000", "data": {"positionMode": 0}})
    )

    def margin(_request: httpx.Request) -> httpx.Response:
        margin_hits["n"] += 1
        return httpx.Response(200, json={"code": "200000", "data": {}})

    respx.post(f"{KUCOIN_FUTURES_URL}/api/v2/position/changeMarginMode").mock(side_effect=margin)
    ad = KuCoinAdapter(
        api_key="k",
        api_secret="s",
        passphrase="p",
        mode="live",
        market_type="usdt_swap",
    )
    ad.connect()
    ad.set_leverage_and_margin("BTC/USDT", 1, "isolated")
    ad.set_leverage_and_margin("BTC/USDT", 1, "isolated")
    assert margin_hits["n"] == 1


def test_paper_place_records_event(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "paper.db")
    cfg = AppConfig(mode=Mode.paper)
    broker = PaperBroker()
    broker.connect()
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.5, ask=100.5)
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.state = ProcessState.running
    mgr.reconciled = True
    sig = NormalizedSignal(
        id="sig-paper-1",
        symbol="BTC/USDT",
        side="long",
        sl=95.0,
        entry=100.0,
        tps=[],
    )
    mgr.handle_signal_opened(sig)
    cur = conn.execute("SELECT COUNT(*) FROM exchange_order_events WHERE outcome='success'")
    assert int(cur.fetchone()[0]) >= 1

@respx.mock
def test_kucoin_business_error_persists_code_and_request_id() -> None:
    respx.post(f"{KUCOIN_SPOT_URL}/api/v1/orders").mock(
        return_value=httpx.Response(
            200,
            json={"code": "200004", "msg": "Balance insufficient", "requestId": "rid-body"},
            headers={"gw-request-id": "rid-hdr"},
        )
    )
    captured: list[dict] = []

    def hook(**kwargs):  # type: ignore[no-untyped-def]
        captured.append(kwargs)

    from tests.test_kucoin_orders import _prime_market, _spot_adapter

    ad = _spot_adapter()
    _prime_market(ad, "BTC/USDT")
    ad.set_event_hook(hook)
    with pytest.raises(ExchangeError) as ei:
        ad.create_order("BTC/USDT", "buy", "market", 0.001, client_order_id="cid-err")
    assert "200004" in str(ei.value)
    assert captured
    ev = captured[0]
    assert ev["venue_code"] == "200004"
    assert ev["venue_message"] == "Balance insufficient"
    assert ev["request_id"] in {"rid-hdr", "rid-body"}


def test_execution_skip_is_recorded(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "skip.db")
    cfg = AppConfig(mode=Mode.paper)
    broker = PaperBroker()
    broker.connect()
    mgr = ExecutionManager(cfg, broker, conn)
    mgr.state = ProcessState.stopped
    sig = NormalizedSignal(
        id="sig-skip-1",
        symbol="BTC/USDT",
        side="long",
        sl=90.0,
        entry=100.0,
        tps=[],
    )
    out = mgr.handle_signal_opened(sig)
    assert out["ok"] is False
    rows = conn.execute("SELECT intent, outcome, detail FROM exchange_order_events").fetchall()
    assert any(
        r["intent"] == "skip" and r["outcome"] == "skipped" and "process_stopped" in str(r["detail"] or "")
        for r in rows
    )

