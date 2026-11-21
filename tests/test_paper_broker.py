"""Paper broker fill / slippage / precision behaviour."""

from __future__ import annotations

import pytest

from signalpilot.exchange.adapter import ExchangeError
from signalpilot.exchange.paper import PaperBroker


def test_market_slippage_reject() -> None:
    broker = PaperBroker(max_slippage_pct=0.1)
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=101.0, bid=100.9, ask=101.1)
    order = broker.create_order(
        "BTC/USDT",
        "buy",
        "market",
        0.01,
        params={"signal_price": 100.0},
    )
    assert order["status"] == "rejected"
    assert order["reject_reason"] == "slippage_exceeded"


def test_limit_fills_when_crossed() -> None:
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    # Ask above limit → resting; then cross so ask <= limit fills.
    broker.set_ticker("BTC/USDT", last=101.0, bid=100.9, ask=101.1)
    order = broker.create_order("BTC/USDT", "buy", "limit", 0.01, 100.0)
    assert order["status"] == "open"
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.0)
    updated = broker.fetch_order(order["id"])
    assert updated is not None
    assert updated["status"] == "closed"
    assert updated["filled"] == 0.01


def test_idempotent_client_order_id() -> None:
    broker = PaperBroker()
    broker.connect()
    broker.seed_market("BTC/USDT")
    broker.set_ticker("BTC/USDT", last=100.0, bid=99.9, ask=100.0)
    a = broker.create_order(
        "BTC/USDT",
        "buy",
        "market",
        0.01,
        client_order_id="mtbtestentry0",
        params={"signal_price": 100},
    )
    b = broker.create_order(
        "BTC/USDT",
        "buy",
        "market",
        0.01,
        client_order_id="mtbtestentry0",
        params={"signal_price": 100},
    )
    assert a["id"] == b["id"]


def test_precision_min_cost() -> None:
    broker = PaperBroker(min_cost=10.0, amount_step=0.001)
    broker.seed_market("BTC/USDT", min_cost=10.0, amount_step=0.001)
    res = broker.amount_to_precision("BTC/USDT", 0.001, 100.0)  # notional 0.1 < 10
    assert not res.ok
    assert res.reject_reason == "below_min_cost"


def test_missing_ticker_raises_on_market() -> None:
    broker = PaperBroker()
    broker.seed_market("ETH/USDT")
    with pytest.raises(ExchangeError):
        broker.create_order("ETH/USDT", "buy", "market", 0.01)
