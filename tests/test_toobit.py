"""Toobit via ccxt: factory, sandbox refusal, precision, reduce_only, stops, leverage.

Verified against:
- Official docs: https://api-docs.toobit.com/
- ccxt source: https://github.com/ccxt/ccxt/blob/master/python/ccxt/toobit.py
  (params.reduceOnly → BUY_CLOSE / SELL_CLOSE; stopPrice/triggerPrice on create_order)
"""

from __future__ import annotations

from typing import Any

import ccxt  # type: ignore[import-untyped]
import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import SandboxUnsupportedError
from signalpilot.exchange.capabilities import CCXT_VENUES, get_capabilities
from signalpilot.exchange.ccxt_adapter import CcxtExchangeAdapter
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.paper import PaperBroker
from signalpilot.secrets import Secrets


def test_toobit_in_ccxt_and_capabilities() -> None:
    assert "toobit" in ccxt.exchanges
    assert "toobit" in CCXT_VENUES
    caps = get_capabilities("toobit")
    assert caps.spot is True
    assert caps.usdt_swap is True
    assert caps.sandbox_supported is False
    assert caps.reduce_only is True
    assert caps.set_leverage is True
    assert caps.set_margin_mode is True
    assert caps.fetch_positions is True
    assert caps.attached_sl_tp is True


def test_paper_factory_uses_paper_broker() -> None:
    cfg = load_config(overrides={"mode": "paper", "exchange": {"name": "toobit"}})
    adapter = create_adapter(cfg, Secrets())
    assert isinstance(adapter, PaperBroker)
    assert adapter.underlying_venue == "toobit"


def test_testnet_refused() -> None:
    cfg = load_config(
        overrides={"mode": "testnet", "exchange": {"name": "toobit", "market_type": "spot"}}
    )
    with pytest.raises(SandboxUnsupportedError):
        create_adapter(cfg, Secrets(exchange_api_key="k", exchange_api_secret="s"))


def test_usdt_swap_connect_allowed_with_reduce_only() -> None:
    adapter = CcxtExchangeAdapter(
        venue="toobit",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        market_type="usdt_swap",
        confirm_no_withdrawal=True,
    )
    adapter.connect()
    assert adapter.capabilities.reduce_only is True
    assert adapter.exchange.options.get("defaultType") == "swap"
    adapter.close()


def test_create_order_passes_reduce_only_param() -> None:
    """ccxt toobit maps params['reduceOnly'] → BUY_CLOSE/SELL_CLOSE."""
    adapter = CcxtExchangeAdapter(
        venue="toobit",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        market_type="usdt_swap",
        confirm_no_withdrawal=True,
    )
    captured: dict[str, Any] = {}

    class _Fake:
        has: dict[str, Any] = {
            "fetchOrder": True,
            "fetchPositions": True,
            "setLeverage": True,
            "setMarginMode": True,
            "createStopLossOrder": False,
            "createStopOrder": False,
        }
        urls = {"api": "https://api.toobit.com", "test": None}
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
            captured["symbol"] = symbol
            captured["type"] = order_type
            captured["side"] = side
            captured["amount"] = amount
            captured["price"] = price
            captured["params"] = dict(params or {})
            return {"id": "1", "symbol": symbol, "side": side, "amount": amount}

        def set_leverage(self, leverage: int, symbol: str | None = None) -> None:
            captured["leverage"] = leverage
            captured["leverage_symbol"] = symbol

        def set_margin_mode(self, margin_mode: str, symbol: str | None = None) -> None:
            captured["margin_mode"] = margin_mode
            captured["margin_symbol"] = symbol

        def close(self) -> None:
            return None

    adapter._exchange = _Fake()  # noqa: SLF001
    adapter.capabilities = get_capabilities("toobit")
    out = adapter.create_order(
        "BTC/USDT:USDT",
        "sell",
        "market",
        0.01,
        reduce_only=True,
        client_order_id="cid-1",
    )
    assert out["id"] == "1"
    assert captured["params"].get("reduceOnly") is True
    assert captured["params"].get("clientOrderId") == "cid-1"
    assert captured["params"].get("newClientOrderId") == "cid-1"

    adapter.set_leverage_and_margin("BTC/USDT:USDT", 10, "isolated")
    assert captured["leverage"] == 10
    assert captured["margin_mode"] == "isolated"

    stop = adapter.place_protective_stop(
        "BTC/USDT:USDT", "sell", 0.01, 50_000.0, reduce_only=True
    )
    assert stop["id"] == "1"
    assert captured["params"].get("reduceOnly") is True
    assert captured["params"].get("stopPrice") == 50_000.0
    assert captured["params"].get("triggerPrice") == 50_000.0


def test_precision_with_fake_markets() -> None:
    adapter = CcxtExchangeAdapter(
        venue="toobit",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        confirm_no_withdrawal=True,
    )

    class _Fake:
        has: dict[str, Any] = {"fetchOrder": True, "fetchPositions": True, "setLeverage": True}
        urls = {"api": "https://api.toobit.com", "test": None}

        def load_markets(self) -> dict[str, Any]:
            return {
                "ETH/USDT": {
                    "symbol": "ETH/USDT",
                    "base": "ETH",
                    "quote": "USDT",
                    "active": True,
                    "precision": {"amount": 0.001, "price": 0.01},
                    "limits": {"amount": {"min": 0.001}, "cost": {"min": 5.0}},
                }
            }

        def amount_to_precision(self, symbol: str, amount: float) -> str:
            return f"{(int(amount * 1000) / 1000):.3f}"

        def price_to_precision(self, symbol: str, price: float) -> str:
            return f"{price:.2f}"

    adapter._exchange = _Fake()  # noqa: SLF001
    markets = adapter.load_markets()
    assert "ETH/USDT" in markets
    ok = adapter.amount_to_precision("ETH/USDT", 0.0129, 2000.0)
    assert ok.ok and ok.amount == 0.012
    bad = adapter.amount_to_precision("ETH/USDT", 0.001, 1.0)
    assert not bad.ok and bad.reject_reason == "below_min_cost"
