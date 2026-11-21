"""CCXT adapter gates: precision, sandbox refusal, timeout reconcile."""

from __future__ import annotations

from typing import Any

import pytest

from signalpilot.config import load_config
from signalpilot.exchange.adapter import SandboxUnsupportedError
from signalpilot.exchange.capabilities import sandbox_urls_are_distinct
from signalpilot.exchange.ccxt_adapter import CcxtExchangeAdapter
from signalpilot.exchange.factory import create_adapter
from signalpilot.secrets import Secrets


class _FakeExchange:
    def __init__(self) -> None:
        self.has = {
            "sandbox": False,
            "fetchPositions": False,
            "setLeverage": False,
            "createStopLossOrder": False,
            "fetchOrder": True,
        }
        self.urls = {"api": {"public": "https://prod.example"}, "test": None}
        self.options: dict[str, Any] = {}
        self._orders: dict[str, dict[str, Any]] = {}
        self.create_calls = 0
        self.fail_next_create = False

    def close(self) -> None:
        return None

    def load_markets(self) -> dict[str, Any]:
        return {
            "BTC/USDT": {
                "symbol": "BTC/USDT",
                "base": "BTC",
                "quote": "USDT",
                "active": True,
                "precision": {"amount": 0.001, "price": 0.01},
                "limits": {"amount": {"min": 0.001}, "cost": {"min": 10.0}},
            }
        }

    def market(self, symbol: str) -> dict[str, Any]:
        return dict(self.load_markets()[symbol])

    def amount_to_precision(self, symbol: str, amount: float) -> str:
        return f"{amount:.3f}"

    def price_to_precision(self, symbol: str, price: float) -> str:
        return f"{price:.2f}"

    def create_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.create_calls += 1
        params = args[5] if len(args) > 5 else kwargs.get("params") or {}
        if self.fail_next_create:
            self.fail_next_create = False
            # Simulate that the order actually landed despite timeout.
            cid = params.get("clientOrderId") or params.get("newClientOrderId")
            order = {
                "id": "ex-1",
                "clientOrderId": cid,
                "symbol": args[0],
                "status": "open",
                "filled": 0,
            }
            self._orders[str(cid)] = order
            raise TimeoutError("network timeout")
        cid = params.get("clientOrderId") or params.get("newClientOrderId") or "x"
        order = {
            "id": f"ex-{self.create_calls}",
            "clientOrderId": cid,
            "symbol": args[0],
            "status": "open",
            "filled": 0,
        }
        self._orders[str(cid)] = order
        return order

    def fetch_order(
        self,
        order_id: Any,
        symbol: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        cid = params.get("clientOrderId")
        if cid and cid in self._orders:
            return self._orders[cid]
        raise Exception("not found")

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return list(self._orders.values())


def test_sandbox_urls_must_differ() -> None:
    assert not sandbox_urls_are_distinct({"api": "https://a", "test": "https://a"})
    assert sandbox_urls_are_distinct({"api": "https://a", "test": "https://b"})


def test_weex_and_lbank_testnet_refused() -> None:
    secrets = Secrets(exchange_api_key="k", exchange_api_secret="s")
    for venue in ("weex", "lbank", "mexc", "xt", "toobit"):
        cfg = load_config(
            overrides={
                "mode": "testnet",
                "exchange": {"name": venue, "market_type": "spot"},
            }
        )
        with pytest.raises(SandboxUnsupportedError):
            create_adapter(cfg, secrets)


def test_precision_rejects_below_min_notional() -> None:
    adapter = CcxtExchangeAdapter(
        venue="binance",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        confirm_no_withdrawal=True,
    )
    fake = _FakeExchange()
    adapter._exchange = fake  # noqa: SLF001 — test seam
    adapter.load_markets()
    res = adapter.amount_to_precision("BTC/USDT", 0.001, 100.0)  # notional 0.1 < 10
    # amount precision ok but min cost fails
    assert not res.ok
    assert res.reject_reason == "below_min_cost"


def test_timeout_then_reconcile_does_not_double() -> None:
    adapter = CcxtExchangeAdapter(
        venue="binance",
        mode="live",
        secrets=Secrets(exchange_api_key="k", exchange_api_secret="s"),
        confirm_no_withdrawal=True,
    )
    fake = _FakeExchange()
    fake.fail_next_create = True
    adapter._exchange = fake  # noqa: SLF001
    order = adapter.create_order(
        "BTC/USDT", "buy", "limit", 0.01, 100.0, client_order_id="mtbcid1"
    )
    assert order["clientOrderId"] == "mtbcid1"
    # Second call with same client id after successful path would create new —
    # ensure first uncertain call reconciled rather than raising.
    assert fake.create_calls == 1
