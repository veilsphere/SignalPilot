"""WEEX via ccxt: factory, sandbox URL equality refusal, reduce_only, stops, leverage.

Verified against:
- Official docs: https://www.weex.com/api-doc
- ccxt source: https://github.com/ccxt/ccxt/blob/master/python/ccxt/weex.py
  (params.reduceOnly; has.createStopLossOrder / createTakeProfitOrder True)
"""

from __future__ import annotations

from typing import Any

import ccxt  # type: ignore[import-untyped]
import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import SandboxUnsupportedError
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
    assert caps.reduce_only is True
    assert caps.attached_sl_tp is True
    ex = ccxt.weex()
    assert ex.has.get("createReduceOnlyOrder") is True
    assert ex.has.get("createStopLossOrder") is True
    assert ex.has.get("createTakeProfitOrder") is True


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


def test_usdt_swap_connect_allowed_with_reduce_only() -> None:
    adapter = CcxtExchangeAdapter(
        venue="weex",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        market_type="usdt_swap",
        confirm_no_withdrawal=True,
    )
    adapter.connect()
    assert adapter.capabilities.reduce_only is True
    assert adapter.exchange.options.get("defaultType") == "swap"
    adapter.close()


def test_create_order_reduce_only_stop_and_leverage() -> None:
    adapter = CcxtExchangeAdapter(
        venue="weex",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        market_type="usdt_swap",
        confirm_no_withdrawal=True,
    )
    captured: dict[str, Any] = {}

    class _Fake:
        has: dict[str, Any] = {
            "sandbox": True,
            "fetchOrder": True,
            "createStopLossOrder": True,
            "createTakeProfitOrder": True,
            "fetchPositions": True,
            "setLeverage": True,
            "setMarginMode": True,
        }
        urls = {
            "api": {"spot": "https://api-spot.weex.com"},
            "test": {"spot": "https://api-spot.weex.com"},
        }
        options: dict[str, Any] = {"defaultType": "swap"}

        def create_order(
            self,
            symbol: str,
            order_type: str,
            side: str,
            amount: float,
            price: float | None = None,
            params: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            captured["params"] = dict(params or {})
            return {"id": "w1", "symbol": symbol, "side": side}

        def set_leverage(self, leverage: int, symbol: str | None = None) -> None:
            captured["leverage"] = leverage

        def set_margin_mode(self, margin_mode: str, symbol: str | None = None) -> None:
            captured["margin_mode"] = margin_mode

        def close(self) -> None:
            return None

    adapter._exchange = _Fake()  # noqa: SLF001
    adapter.capabilities = get_capabilities("weex")
    adapter.create_order("BTC/USDT:USDT", "sell", "market", 0.01, reduce_only=True)
    assert captured["params"].get("reduceOnly") is True

    adapter.set_leverage_and_margin("BTC/USDT:USDT", 12, "isolated")
    assert captured["leverage"] == 12
    assert captured["margin_mode"] == "isolated"

    adapter.place_protective_stop("BTC/USDT:USDT", "sell", 0.01, 55_000.0)
    assert captured["params"].get("stopLossPrice") == 55_000.0
    assert captured["params"].get("reduceOnly") is True

    adapter.place_take_profit("BTC/USDT:USDT", "sell", 0.01, 70_000.0)
    assert captured["params"].get("takeProfitPrice") == 70_000.0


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
