"""MEXC via ccxt: factory, sandbox refusal, precision, reduce_only, stops, leverage.

Verified against:
- Official futures docs: https://www.mexc.com/api-docs/futures/integration-guide
- Official spot docs: https://www.mexc.com/api-docs/spot-v3/introduction
- ccxt source: https://github.com/ccxt/ccxt/blob/master/python/ccxt/mexc.py
  (params.reduceOnly on contract; has.createReduceOnlyOrder / createStopOrder True)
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


def test_mexc_in_ccxt_and_capabilities() -> None:
    assert "mexc" in ccxt.exchanges
    assert "mexc" in CCXT_VENUES
    caps = get_capabilities("mexc")
    assert caps.spot is True
    assert caps.usdt_swap is True
    assert caps.sandbox_supported is False
    assert caps.reduce_only is True
    assert caps.set_leverage is True
    assert caps.attached_sl_tp is True
    ex = ccxt.mexc()
    assert ex.has.get("createReduceOnlyOrder") is True
    assert ex.has.get("createStopOrder") is True


def test_paper_factory_uses_paper_broker() -> None:
    cfg = load_config(overrides={"mode": "paper", "exchange": {"name": "mexc"}})
    adapter = create_adapter(cfg, Secrets())
    assert isinstance(adapter, PaperBroker)
    assert adapter.underlying_venue == "mexc"


def test_testnet_refused() -> None:
    cfg = load_config(
        overrides={"mode": "testnet", "exchange": {"name": "mexc", "market_type": "spot"}}
    )
    with pytest.raises(SandboxUnsupportedError):
        create_adapter(cfg, Secrets(exchange_api_key="k", exchange_api_secret="s"))


def test_usdt_swap_connect_allowed_with_reduce_only() -> None:
    adapter = CcxtExchangeAdapter(
        venue="mexc",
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
        venue="mexc",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        market_type="usdt_swap",
        confirm_no_withdrawal=True,
    )
    captured: dict[str, Any] = {}

    class _Fake:
        has: dict[str, Any] = {
            "fetchOrder": True,
            "createStopOrder": True,
            "fetchPositions": True,
            "setLeverage": True,
            "setMarginMode": True,
            "createStopLossOrder": False,
        }
        urls = {"api": "https://api.mexc.com", "test": None}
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
            captured["side"] = side
            return {"id": "m1", "symbol": symbol, "side": side}

        def set_leverage(self, leverage: int, symbol: str | None = None) -> None:
            captured["leverage"] = leverage

        def set_margin_mode(self, margin_mode: str, symbol: str | None = None) -> None:
            captured["margin_mode"] = margin_mode

        def close(self) -> None:
            return None

    adapter._exchange = _Fake()  # noqa: SLF001
    adapter.capabilities = get_capabilities("mexc")
    adapter.create_order("BTC/USDT:USDT", "sell", "market", 1.0, reduce_only=True)
    assert captured["params"].get("reduceOnly") is True

    adapter.set_leverage_and_margin("BTC/USDT:USDT", 5, "cross")
    assert captured["leverage"] == 5
    assert captured["margin_mode"] == "cross"

    adapter.place_protective_stop("BTC/USDT:USDT", "sell", 1.0, 50_000.0)
    assert captured["params"].get("stopPrice") == 50_000.0
    assert captured["params"].get("reduceOnly") is True


def test_precision_with_fake_markets() -> None:
    adapter = CcxtExchangeAdapter(
        venue="mexc",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        confirm_no_withdrawal=True,
    )

    class _Fake:
        has: dict[str, Any] = {
            "fetchOrder": True,
            "createStopOrder": True,
            "fetchPositions": True,
            "setLeverage": True,
        }
        urls = {"api": "https://api.mexc.com", "test": None}

        def load_markets(self) -> dict[str, Any]:
            return {
                "BTC/USDT": {
                    "symbol": "BTC/USDT",
                    "base": "BTC",
                    "quote": "USDT",
                    "active": True,
                    "precision": {"amount": 0.0001, "price": 0.01},
                    "limits": {"amount": {"min": 0.0001}, "cost": {"min": 1.0}},
                }
            }

        def amount_to_precision(self, symbol: str, amount: float) -> str:
            return f"{(int(amount * 10_000) / 10_000):.4f}"

        def price_to_precision(self, symbol: str, price: float) -> str:
            return f"{price:.2f}"

    adapter._exchange = _Fake()  # noqa: SLF001
    markets = adapter.load_markets()
    assert "BTC/USDT" in markets
    ok = adapter.amount_to_precision("BTC/USDT", 0.00019, 50_000.0)
    assert ok.ok and ok.amount == 0.0001
    bad = adapter.amount_to_precision("BTC/USDT", 0.0001, 5.0)  # notional 0.5 < 1
    assert not bad.ok and bad.reject_reason == "below_min_cost"
