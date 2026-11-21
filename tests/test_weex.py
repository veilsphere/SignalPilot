"""WEEX via ccxt: factory, sandbox URL equality refusal, precision."""

from __future__ import annotations

from typing import Any

import ccxt
import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import CapabilityError, SandboxUnsupportedError
from signalpilot.exchange.capabilities import (
    CCXT_VENUES,
    get_capabilities,
    sandbox_urls_are_distinct,
)
from signalpilot.exchange.ccxt_adapter import CcxtExchangeAdapter
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.paper import PaperBroker
from signalpilot.secrets import Secrets


def test_weex_in_ccxt_and_capabilities() -> None:
    assert "weex" in ccxt.exchanges
    assert "weex" in CCXT_VENUES
    caps = get_capabilities("weex")
    assert caps.spot is True
    assert caps.usdt_swap is True
    assert caps.sandbox_supported is False  # test URLs == production
    assert caps.reduce_only is False


def test_weex_ccxt_sandbox_urls_not_distinct() -> None:
    ex = ccxt.weex()
    # Official ccxt mapping: has.sandbox True but test == api (prod risk).
    assert ex.has.get("sandbox") is True
    assert not sandbox_urls_are_distinct(ex.urls)


def test_paper_factory_uses_paper_broker() -> None:
    cfg = load_config(overrides={"mode": "paper", "exchange": {"name": "weex"}})
    adapter = create_adapter(cfg, Secrets())
    assert isinstance(adapter, PaperBroker)
    assert adapter.underlying_venue == "weex"


def test_testnet_refused() -> None:
    cfg = load_config(
        overrides={"mode": "testnet", "exchange": {"name": "weex", "market_type": "spot"}}
    )
    with pytest.raises(SandboxUnsupportedError):
        create_adapter(cfg, Secrets(exchange_api_key="k", exchange_api_secret="s"))


def test_usdt_swap_refused_without_reduce_only() -> None:
    adapter = CcxtExchangeAdapter(
        venue="weex",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        market_type="usdt_swap",
        confirm_no_withdrawal=True,
    )
    with pytest.raises(CapabilityError, match="reduce_only"):
        adapter.connect()


def test_precision_with_fake_markets() -> None:
    adapter = CcxtExchangeAdapter(
        venue="weex",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        confirm_no_withdrawal=True,
    )

    class _Fake:
        has: dict[str, Any] = {
            "sandbox": True,
            "fetchOrder": True,
            "createStopLossOrder": True,
            "fetchPositions": True,
            "setLeverage": True,
        }
        urls = {
            "api": {"spot": "https://api-spot.weex.com"},
            "test": {"spot": "https://api-spot.weex.com"},
        }

        def load_markets(self) -> dict[str, Any]:
            return {
                "BTC/USDT": {
                    "symbol": "BTC/USDT",
                    "base": "BTC",
                    "quote": "USDT",
                    "active": True,
                    "precision": {"amount": 0.0001, "price": 0.1},
                    "limits": {"amount": {"min": 0.0001}, "cost": {"min": 5.0}},
                }
            }

        def amount_to_precision(self, symbol: str, amount: float) -> str:
            return f"{(int(amount * 10_000) / 10_000):.4f}"

        def price_to_precision(self, symbol: str, price: float) -> str:
            return f"{price:.1f}"

    adapter._exchange = _Fake()  # noqa: SLF001
    markets = adapter.load_markets()
    assert "BTC/USDT" in markets
    ok = adapter.amount_to_precision("BTC/USDT", 0.00025, 40_000.0)
    assert ok.ok and ok.amount == 0.0002
    bad = adapter.amount_to_precision("BTC/USDT", 0.0001, 10.0)
    assert not bad.ok and bad.reject_reason == "below_min_cost"
