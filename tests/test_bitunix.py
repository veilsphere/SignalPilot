"""Bitunix native adapter: signing, symbol map, precision, mocked HTTP."""

from __future__ import annotations

import hashlib

import httpx
import pytest
import respx

from signalpilot.exchange.adapter import SandboxUnsupportedError
from signalpilot.exchange.bitunix import (
    BITUNIX_BASE_URL,
    BitunixAdapter,
    bitunix_sign,
    compact_json,
    from_bitunix_symbol,
    sorted_query_concat,
    to_bitunix_symbol,
)


def test_symbol_mapping() -> None:
    assert to_bitunix_symbol("BTC/USDT") == "BTCUSDT"
    assert to_bitunix_symbol("BTC/USDT:USDT") == "BTCUSDT"
    assert from_bitunix_symbol("BTCUSDT") == "BTC/USDT"


def test_sorted_query_concat_matches_docs_style() -> None:
    # Official example concatenates without '&': id=1uid=200
    assert sorted_query_concat({"id": 1, "uid": 200}) == "id=1uid=200"


def test_sign_double_sha256() -> None:
    nonce = "17832"
    timestamp = "1724285700000"
    api_key = "9a25209b66004da404d9ddcb48d1e11f"
    secret = "testsecret"
    body = {"symbol": "BTCUSDT"}
    sign = bitunix_sign(
        nonce=nonce,
        timestamp=timestamp,
        api_key=api_key,
        secret_key=secret,
        query_params=None,
        body=body,
    )
    digest = hashlib.sha256(
        f"{nonce}{timestamp}{api_key}{compact_json(body)}".encode()
    ).hexdigest()
    expected = hashlib.sha256(f"{digest}{secret}".encode()).hexdigest()
    assert sign == expected


def test_refuses_testnet() -> None:
    with pytest.raises(SandboxUnsupportedError):
        BitunixAdapter(api_key="k", api_secret="s", mode="testnet")


@respx.mock
def test_load_markets_and_precision() -> None:
    respx.get(f"{BITUNIX_BASE_URL}/api/spot/v1/common/coin_pair/list").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": [
                    {
                        "base": "BTC",
                        "quote": "USDT",
                        "basePrecision": "4",
                        "quotePrecision": "2",
                        "minVolume": "0.0001",
                        # Docs: minPrice = "Minimum trading amount" (quote notional).
                        "minPrice": "10",
                        "isOpen": "1",
                    }
                ],
            },
        )
    )
    adapter = BitunixAdapter(api_key="k", api_secret="s", mode="live")
    markets = adapter.load_markets()
    assert "BTC/USDT" in markets
    assert markets["BTC/USDT"].min_cost == 10.0
    # 0.00015 → step 1e-4 → 0.0001; cost 0.0001*100000 = 10 meets min_cost.
    prec = adapter.amount_to_precision("BTC/USDT", 0.00015, 100_000.0)
    assert prec.ok
    assert prec.amount == 0.0001
    bad_vol = adapter.amount_to_precision("BTC/USDT", 0.00001, 100_000.0)
    assert not bad_vol.ok
    assert bad_vol.reject_reason == "below_min_size"
    # Same qty at low price fails min notional (docs minPrice).
    bad_cost = adapter.amount_to_precision("BTC/USDT", 0.00015, 100.0)
    assert not bad_cost.ok
    assert bad_cost.reject_reason == "below_min_cost"
    adapter.close()


@respx.mock
def test_place_and_cancel_order_signed() -> None:
    place = respx.post(f"{BITUNIX_BASE_URL}/api/spot/v1/order/place_order").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "orderId": "99",
                    "side": 2,
                    "type": 1,
                    "volume": "0.01",
                    "price": "100",
                    "symbol": "BTCUSDT",
                    "placeStatus": "1",
                },
            },
        )
    )
    cancel = respx.post(f"{BITUNIX_BASE_URL}/api/spot/v1/order/cancel").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": None})
    )
    adapter = BitunixAdapter(api_key="k", api_secret="s", mode="live")
    order = adapter.create_order("BTC/USDT", "buy", "limit", 0.01, 100.0)
    assert order["id"] == "99"
    assert place.called
    req = place.calls.last.request
    assert "api-key" in req.headers
    assert "sign" in req.headers
    assert "nonce" in req.headers
    adapter.cancel_order("99", "BTC/USDT")
    assert cancel.called
    adapter.close()
