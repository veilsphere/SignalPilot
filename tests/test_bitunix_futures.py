"""Bitunix native USDT-M futures adapter: signing, reduceOnly, leverage, TP/SL.

Official docs cited in signalpilot/exchange/bitunix_futures.py
(openapidoc.bitunix.com / www.bitunix.com/api-docs/futures/).
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from signalpilot.config import load_config
from signalpilot.exchange.adapter import CapabilityError, SandboxUnsupportedError
from signalpilot.exchange.bitunix_futures import (
    BITUNIX_FUTURES_BASE_URL,
    BitunixFuturesAdapter,
)
from signalpilot.exchange.capabilities import get_capabilities
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.paper import PaperBroker
from signalpilot.secrets import Secrets


def test_capabilities_enable_futures() -> None:
    caps = get_capabilities("bitunix")
    assert caps.usdt_swap is True
    assert caps.reduce_only is True
    assert caps.set_leverage is True
    assert caps.set_margin_mode is True
    assert caps.fetch_positions is True
    assert caps.attached_sl_tp is True
    assert caps.client_order_id is True


def test_paper_factory_still_paper() -> None:
    cfg = load_config(
        overrides={
            "mode": "paper",
            "exchange": {"name": "bitunix", "market_type": "usdt_swap"},
        }
    )
    adapter = create_adapter(cfg, Secrets())
    assert isinstance(adapter, PaperBroker)


def test_factory_wires_futures_adapter() -> None:
    cfg = load_config(
        overrides={
            "mode": "live",
            "exchange": {
                "name": "bitunix",
                "market_type": "usdt_swap",
                "i_confirm_no_withdrawal_permission": True,
            },
        }
    )
    adapter = create_adapter(cfg, Secrets(exchange_api_key="k", exchange_api_secret="s"))
    assert isinstance(adapter, BitunixFuturesAdapter)


def test_refuses_testnet() -> None:
    with pytest.raises(SandboxUnsupportedError):
        BitunixFuturesAdapter(api_key="k", api_secret="s", mode="testnet")


@respx.mock
def test_load_markets_and_ticker_public() -> None:
    respx.get(f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/market/trading_pairs").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "Success",
                "data": [
                    {
                        "symbol": "BTCUSDT",
                        "base": "BTC",
                        "quote": "USDT",
                        "minTradeVolume": "0.0001",
                        "basePrecision": 4,
                        "quotePrecision": 1,
                        "symbolStatus": "OPEN",
                        "isApiSupported": True,
                    }
                ],
            },
        )
    )
    respx.get(f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/market/tickers").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": [
                    {
                        "symbol": "BTCUSDT",
                        "lastPrice": "58000.1",
                        "markPrice": "58001.0",
                        "last": "58000.1",
                    }
                ],
            },
        )
    )
    adapter = BitunixFuturesAdapter(api_key="k", api_secret="s", mode="live")
    markets = adapter.load_markets()
    assert "BTC/USDT:USDT" in markets
    assert markets["BTC/USDT:USDT"].amount_step == 0.0001
    assert markets["BTC/USDT:USDT"].price_step == 0.1
    prec = adapter.amount_to_precision("BTC/USDT:USDT", 0.00015, 58_000.0)
    assert prec.ok and prec.amount == 0.0001
    ticker = adapter.fetch_ticker("BTC/USDT:USDT")
    assert ticker["last"] == 58000.1
    adapter.close()


@respx.mock
def test_place_order_reduce_only_and_client_id() -> None:
    # No open hedge position → ONE_WAY reduceOnly only (no tradeSide).
    respx.get(
        f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/position/get_pending_positions"
    ).mock(return_value=httpx.Response(200, json={"code": 0, "data": []}))
    place = respx.post(f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/trade/place_order").mock(
        return_value=httpx.Response(
            200,
            json={"code": 0, "data": {"orderId": "oid-1", "clientId": "cid-1"}, "msg": "Success"},
        )
    )
    adapter = BitunixFuturesAdapter(api_key="k", api_secret="s", mode="live")
    order = adapter.create_order(
        "BTC/USDT:USDT",
        "sell",
        "market",
        0.01,
        reduce_only=True,
        client_order_id="cid-1",
    )
    assert order["id"] == "oid-1"
    assert order["clientOrderId"] == "cid-1"
    assert place.called
    body = json.loads(place.calls.last.request.content.decode())
    assert body["symbol"] == "BTCUSDT"
    assert body["side"] == "SELL"
    assert body["orderType"] == "MARKET"
    assert body["reduceOnly"] is True
    assert body["clientId"] == "cid-1"
    assert "tradeSide" not in body
    req = place.calls.last.request
    assert "api-key" in req.headers
    assert "sign" in req.headers
    assert "nonce" in req.headers
    assert "timestamp" in req.headers
    adapter.close()


@respx.mock
def test_hedge_close_attaches_trade_side_and_position_id() -> None:
    respx.get(
        f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/position/get_pending_positions"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": [
                    {
                        "positionId": "pos-9",
                        "symbol": "BTCUSDT",
                        "qty": "0.5",
                        "side": "LONG",
                        "positionMode": "HEDGE",
                        "marginMode": "ISOLATION",
                        "leverage": 10,
                    }
                ],
            },
        )
    )
    place = respx.post(f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/trade/place_order").mock(
        return_value=httpx.Response(
            200, json={"code": 0, "data": {"orderId": "oid-2", "clientId": None}}
        )
    )
    adapter = BitunixFuturesAdapter(api_key="k", api_secret="s", mode="live")
    adapter.create_order("BTC/USDT:USDT", "sell", "market", 0.5, reduce_only=True)
    body = json.loads(place.calls.last.request.content.decode())
    assert body["reduceOnly"] is True
    assert body["tradeSide"] == "CLOSE"
    assert body["positionId"] == "pos-9"
    assert body["side"] == "BUY"  # close long
    adapter.close()


@respx.mock
def test_set_leverage_and_margin_mode() -> None:
    margin = respx.post(
        f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/account/change_margin_mode"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"marginMode": "ISOLATION", "symbol": "BTCUSDT", "marginCoin": "USDT"},
            },
        )
    )
    lev = respx.post(
        f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/account/change_leverage"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": [{"marginCoin": "USDT", "leverage": 12, "symbol": "BTCUSDT"}],
            },
        )
    )
    adapter = BitunixFuturesAdapter(api_key="k", api_secret="s", mode="live")
    adapter.set_leverage_and_margin("BTC/USDT:USDT", 12, "isolated")
    assert margin.called and lev.called
    mbody = json.loads(margin.calls.last.request.content.decode())
    assert mbody == {
        "marginMode": "ISOLATION",
        "symbol": "BTCUSDT",
        "marginCoin": "USDT",
    }
    lbody = json.loads(lev.calls.last.request.content.decode())
    assert lbody == {"symbol": "BTCUSDT", "leverage": 12, "marginCoin": "USDT"}
    adapter.close()


@respx.mock
def test_place_stop_and_tp_require_position() -> None:
    respx.get(
        f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/position/get_pending_positions"
    ).mock(return_value=httpx.Response(200, json={"code": 0, "data": []}))
    adapter = BitunixFuturesAdapter(api_key="k", api_secret="s", mode="live")
    with pytest.raises(CapabilityError, match="positionId"):
        adapter.place_protective_stop("BTC/USDT:USDT", "sell", 0.01, 50_000.0)
    adapter.close()


@respx.mock
def test_place_stop_loss_tpsl_endpoint() -> None:
    respx.get(
        f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/position/get_pending_positions"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": [
                    {
                        "positionId": "pos-1",
                        "symbol": "BTCUSDT",
                        "qty": "0.01",
                        "side": "LONG",
                        "positionMode": "ONE_WAY",
                    }
                ],
            },
        )
    )
    tpsl = respx.post(f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/tpsl/place_order").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"orderId": "tpsl-1"}})
    )
    adapter = BitunixFuturesAdapter(api_key="k", api_secret="s", mode="live")
    out = adapter.place_protective_stop("BTC/USDT:USDT", "sell", 0.01, 55_000.0)
    assert out["id"] == "tpsl-1"
    body = json.loads(tpsl.calls.last.request.content.decode())
    assert body["positionId"] == "pos-1"
    assert body["slPrice"] == "55000.0"
    assert body["slQty"] == "0.01"
    assert body["slOrderType"] == "MARKET"

    tp = adapter.place_take_profit("BTC/USDT:USDT", "sell", 0.01, 70_000.0)
    assert tp["id"] == "tpsl-1"
    tp_body = json.loads(tpsl.calls.last.request.content.decode())
    assert tp_body["tpPrice"] == "70000.0"
    assert tp_body["tpQty"] == "0.01"
    adapter.close()


@respx.mock
def test_cancel_and_fetch_open_orders() -> None:
    respx.get(
        f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/trade/get_pending_orders"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "orderList": [
                        {
                            "orderId": "111",
                            "symbol": "BTCUSDT",
                            "qty": "0.1",
                            "tradeQty": "0",
                            "side": "BUY",
                            "orderType": "LIMIT",
                            "price": "50000",
                            "status": "NEW",
                            "clientId": "c1",
                            "reduceOnly": False,
                        }
                    ],
                    "total": 1,
                },
            },
        )
    )
    cancel = respx.post(
        f"{BITUNIX_FUTURES_BASE_URL}/api/v1/futures/trade/cancel_orders"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"successList": [{"orderId": "111"}], "failureList": []},
            },
        )
    )
    adapter = BitunixFuturesAdapter(api_key="k", api_secret="s", mode="live")
    opens = adapter.fetch_open_orders("BTC/USDT:USDT")
    assert len(opens) == 1
    assert opens[0]["id"] == "111"
    assert opens[0]["clientOrderId"] == "c1"
    adapter.cancel_order("111", "BTC/USDT:USDT")
    assert cancel.called
    cbody = json.loads(cancel.calls.last.request.content.decode())
    assert cbody["symbol"] == "BTCUSDT"
    assert cbody["orderList"] == [{"orderId": "111"}]
    adapter.close()
