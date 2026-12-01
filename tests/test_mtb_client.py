"""Phase 1: MyTraderBot HTTP client (respx, no real network)."""

from __future__ import annotations

import httpx
import pytest
import respx

from signalpilot.signals.client import (
    MtbAuthError,
    MtbClient,
    MtbRateLimitError,
)


@pytest.fixture
def client() -> MtbClient:
    return MtbClient(
        base_url="https://mytraderbot.online/api/v1",
        api_key="mtb_live_testkey",
        rate_limit_per_minute=50,
        user_agent="signalpilot/0.2.0",
    )


@respx.mock
def test_get_me_and_user_agent(client: MtbClient) -> None:
    route = respx.get("https://mytraderbot.online/api/v1/ext/me").mock(
        return_value=httpx.Response(200, json={"plan": "pro", "email": "a@b.c"})
    )
    me = client.get_me()
    assert me["plan"] == "pro"
    assert route.calls.last.request.headers["X-API-Key"] == "mtb_live_testkey"
    assert route.calls.last.request.headers["User-Agent"] == "signalpilot/0.2.0"
    client.close()


@respx.mock
def test_list_signals_normalizes(client: MtbClient) -> None:
    respx.get("https://mytraderbot.online/api/v1/ext/signals").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "1",
                        "symbol": "BTCUSDT",
                        "side": "long",
                        "sl": 1,
                        "tp": 2,
                    },
                    {"symbol": "NOID"},
                ]
            },
        )
    )
    signals = client.list_signals(only_open=True, limit=10)
    assert len(signals) == 1
    assert signals[0].id == "1"
    client.close()


@respx.mock
def test_auth_error_surfaces_body(client: MtbClient) -> None:
    respx.get("https://mytraderbot.online/api/v1/ext/signals").mock(
        return_value=httpx.Response(401, json={"detail": "api_key_required"})
    )
    with pytest.raises(MtbAuthError) as excinfo:
        client.list_signals()
    assert excinfo.value.status_code == 401
    assert excinfo.value.body == {"detail": "api_key_required"}
    assert "api_key_required" in str(excinfo.value)
    client.close()


@respx.mock
def test_429_honors_retry_after_then_succeeds(client: MtbClient) -> None:
    route = respx.get("https://mytraderbot.online/api/v1/ext/me")
    route.side_effect = [
        httpx.Response(429, json={"detail": "slow_down"}, headers={"Retry-After": "0"}),
        httpx.Response(200, json={"ok": True}),
    ]
    assert client.get_me() == {"ok": True}
    assert route.call_count == 2
    client.close()


@respx.mock
def test_refuses_lab_routes(client: MtbClient) -> None:
    from signalpilot.signals.client import MtbClientError

    with pytest.raises(MtbClientError, match="lab"):
        client.request("GET", "/lab/secret")
    client.close()


@respx.mock
def test_get_signal_by_id(client: MtbClient) -> None:
    respx.get("https://mytraderbot.online/api/v1/ext/signals/abc").mock(
        return_value=httpx.Response(
            200,
            json={"id": "abc", "symbol": "ETHUSDT", "direction": "sell", "sl": 1, "tp": 2},
        )
    )
    sig = client.get_signal("abc")
    assert sig.id == "abc"
    assert sig.side == "short"
    client.close()


def test_rate_limit_error_type() -> None:
    err = MtbRateLimitError("x", retry_after=1.5)
    assert err.retry_after == 1.5
