"""XT via ccxt: factory, sandbox refusal, precision, reduce_only swap gate."""

from __future__ import annotations

from typing import Any

import ccxt
import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import CapabilityError, SandboxUnsupportedError
from signalpilot.exchange.capabilities import CCXT_VENUES, get_capabilities
from signalpilot.exchange.ccxt_adapter import CcxtExchangeAdapter
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.paper import PaperBroker
from signalpilot.secrets import Secrets


def test_xt_in_ccxt_and_capabilities() -> None:
    assert "xt" in ccxt.exchanges
    assert "xt" in CCXT_VENUES
    caps = get_capabilities("xt")
    assert caps.spot is True
    assert caps.usdt_swap is True
    assert caps.sandbox_supported is False
    assert caps.reduce_only is False


def test_paper_factory_uses_paper_broker() -> None:
    cfg = load_config(overrides={"mode": "paper", "exchange": {"name": "xt"}})
    adapter = create_adapter(cfg, Secrets())
    assert isinstance(adapter, PaperBroker)
    assert adapter.underlying_venue == "xt"


def test_testnet_refused() -> None:
    cfg = load_config(
        overrides={"mode": "testnet", "exchange": {"name": "xt", "market_type": "spot"}}
    )
    with pytest.raises(SandboxUnsupportedError):
        create_adapter(cfg, Secrets(exchange_api_key="k", exchange_api_secret="s"))


def test_usdt_swap_refused_without_reduce_only() -> None:
    adapter = CcxtExchangeAdapter(
        venue="xt",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        market_type="usdt_swap",
        confirm_no_withdrawal=True,
    )
    with pytest.raises(CapabilityError, match="reduce_only"):
        adapter.connect()


def test_precision_with_fake_markets() -> None:
    adapter = CcxtExchangeAdapter(
        venue="xt",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        confirm_no_withdrawal=True,
    )

    class _Fake:
        has: dict[str, Any] = {"fetchOrder": True, "fetchPositions": True, "setLeverage": True}
        urls = {"api": "https://sapi.xt.com", "test": None}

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
