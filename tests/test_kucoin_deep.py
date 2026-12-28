"""KuCoin deep: account mode, bullet-private, UNSUPPORTED hedge."""

from __future__ import annotations

import httpx
import pytest
import respx

from signalpilot.exchange.adapter import CapabilityError
from signalpilot.exchange.kucoin import KUCOIN_SPOT_URL, KuCoinAdapter
from signalpilot.exchange.kucoin_capabilities import KuCoinAccountMode
from signalpilot.exchange.kucoin_ws import fetch_private_bullet


@respx.mock
def test_detect_classic_account() -> None:
    respx.get(f"{KUCOIN_SPOT_URL}/api/v1/accounts").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "200000",
                "data": [{"type": "trade", "currency": "USDT", "available": "1"}],
            },
        )
    )
    ad = KuCoinAdapter(
        api_key="k",
        api_secret="s",
        passphrase="p",
        mode="live",
        market_type="spot",
    )
    ad.connect()
    assert ad.detect_account_mode() == KuCoinAccountMode.classic


@respx.mock
def test_hedge_mode_unsupported_on_spot() -> None:
    ad = KuCoinAdapter(api_key="k", api_secret="s", passphrase="p", mode="live", market_type="spot")
    ad.connect()
    with pytest.raises(CapabilityError, match="UNSUPPORTED"):
        ad.set_position_mode(hedge=True)


@respx.mock
def test_fetch_private_bullet_mock() -> None:
    respx.post(f"{KUCOIN_SPOT_URL}/api/v1/bullet-private").mock(
        return_value=httpx.Response(
            200,
            json={"code": "200000", "data": {"token": "tok", "instanceServers": []}},
        )
    )
    client = httpx.Client(base_url=KUCOIN_SPOT_URL)
    data = fetch_private_bullet(
        client,
        base_url=KUCOIN_SPOT_URL,
        api_sign_headers={"KC-API-KEY": "k"},
    )
    assert data["token"] == "tok"
    client.close()
