"""LBank via ccxt: factory routing, sandbox refusal, precision, spot-only gate."""

from __future__ import annotations

from typing import Any

import ccxt
import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import CapabilityError, ExchangeError, SandboxUnsupportedError
from signalpilot.exchange.capabilities import CCXT_VENUES, get_capabilities
from signalpilot.exchange.ccxt_adapter import CcxtExchangeAdapter
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.paper import PaperBroker
from signalpilot.secrets import Secrets


def test_lbank_in_ccxt_and_capabilities() -> None:
    assert "lbank" in ccxt.exchanges
    assert "lbank" in CCXT_VENUES
    caps = get_capabilities("lbank")
    assert caps.spot is True
    assert caps.usdt_swap is False
    assert caps.sandbox_supported is False
    assert caps.reduce_only is False
    # Retail/public API discontinued — institutional-only (docs issue #34).
    assert "institutional" in caps.notes.lower()
    assert "discontinued" in caps.notes.lower()


def test_paper_factory_uses_paper_broker() -> None:
    cfg = load_config(overrides={"mode": "paper", "exchange": {"name": "lbank"}})
    adapter = create_adapter(cfg, Secrets())
    assert isinstance(adapter, PaperBroker)
    assert adapter.underlying_venue == "lbank"


def test_testnet_refused() -> None:
    cfg = load_config(
        overrides={"mode": "testnet", "exchange": {"name": "lbank", "market_type": "spot"}}
    )
    with pytest.raises(SandboxUnsupportedError):
        create_adapter(cfg, Secrets(exchange_api_key="k", exchange_api_secret="s"))


def test_live_requires_withdrawal_confirm() -> None:
    adapter = CcxtExchangeAdapter(
        venue="lbank",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        confirm_no_withdrawal=False,
    )
    with pytest.raises(ExchangeError, match="i_confirm_no_withdrawal"):
        adapter.connect()


def test_usdt_swap_refused() -> None:
    adapter = CcxtExchangeAdapter(
        venue="lbank",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        market_type="usdt_swap",
        confirm_no_withdrawal=True,
    )
    with pytest.raises(CapabilityError, match="usdt_swap"):
        adapter.connect()


def test_precision_and_symbol_map_with_fake_markets() -> None:
    adapter = CcxtExchangeAdapter(
        venue="lbank",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        confirm_no_withdrawal=True,
    )

    class _Fake:
        has: dict[str, Any] = {"fetchOrder": True}
        urls = {"api": "https://api.lbank.info", "test": None}

        def load_markets(self) -> dict[str, Any]:
            return {
                "BTC/USDT": {
                    "symbol": "BTC/USDT",
                    "base": "BTC",
                    "quote": "USDT",
                    "active": True,
                    "precision": {"amount": 0.0001, "price": 0.01},
                    "limits": {"amount": {"min": 0.0001}, "cost": {"min": 5.0}},
                }
            }

        def amount_to_precision(self, symbol: str, amount: float) -> str:
            return f"{(int(amount * 10_000) / 10_000):.4f}"

        def price_to_precision(self, symbol: str, price: float) -> str:
            return f"{price:.2f}"

    adapter._exchange = _Fake()  # noqa: SLF001
    markets = adapter.load_markets()
    assert "BTC/USDT" in markets
    assert markets["BTC/USDT"].min_cost == 5.0
    ok = adapter.amount_to_precision("BTC/USDT", 0.00123, 50_000.0)
    assert ok.ok
    assert ok.amount == 0.0012
    bad = adapter.amount_to_precision("BTC/USDT", 0.0001, 10.0)  # notional 1 < 5
    assert not bad.ok
    assert bad.reject_reason == "below_min_cost"
