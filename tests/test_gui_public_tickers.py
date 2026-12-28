"""Public header tickers — formatting, KuCoin fetch, and partial route."""

from __future__ import annotations

import re

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from signalpilot.gui import public_tickers as pt
from signalpilot.gui.app import create_app
from signalpilot.gui.public_tickers import (
    _KUCOIN_ALL,
    fetch_header_tickers,
    format_change,
    format_last,
)
from tests.gui_login_helpers import ensure_gui_password_and_login


@pytest.fixture(autouse=True)
def _clear_ticker_cache() -> None:
    pt._cache = None
    yield
    pt._cache = None


def test_format_last() -> None:
    assert format_last(None) == "—"
    assert format_last(42_500.12) == "42,500.12"
    assert format_last(123.456789) == "123.4568"
    assert format_last(0.051234) == "0.051234"


def test_format_change() -> None:
    assert format_change(None) == ""
    assert format_change(1.25) == "+1.25%"
    assert format_change(-0.5) == "-0.50%"
    assert format_change(0.0) == "0.00%"


@respx.mock
def test_fetch_failure_returns_all_not_ok() -> None:
    respx.get(_KUCOIN_ALL).mock(return_value=httpx.Response(503, text="down"))
    rows = fetch_header_tickers(force=True)
    assert len(rows) == 3
    assert all(not r["ok"] for r in rows)
    assert all(r["last"] is None for r in rows)
    symbols = {r["symbol"] for r in rows}
    assert symbols == {"BTC/USDT", "ETH/USDT", "BNB/USDT"}


@respx.mock
def test_fetch_invalid_payload_returns_not_ok() -> None:
    respx.get(_KUCOIN_ALL).mock(return_value=httpx.Response(200, json={"data": {}}))
    rows = fetch_header_tickers(force=True)
    assert all(not r["ok"] for r in rows)


@respx.mock
def test_fetch_parses_three_symbols() -> None:
    respx.get(_KUCOIN_ALL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "ticker": [
                        {"symbol": "BTC-USDT", "last": "95000.5", "changeRate": "0.012"},
                        {"symbol": "ETH-USDT", "last": "3500.25", "changeRate": "-0.004"},
                        {"symbol": "BNB-USDT", "last": "600", "changeRate": "0"},
                    ]
                }
            },
        )
    )
    rows = fetch_header_tickers(force=True)
    by = {r["symbol"]: r for r in rows}
    assert by["BTC/USDT"]["ok"] is True
    assert by["BTC/USDT"]["last"] == 95000.5
    assert by["BTC/USDT"]["change_pct"] == pytest.approx(1.2)
    assert by["ETH/USDT"]["change_pct"] == pytest.approx(-0.4)
    assert by["BNB/USDT"]["last"] == 600.0


@pytest.fixture
def gui_client(tmp_path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    root = tmp_path
    monkeypatch.chdir(root)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (root / "configs").mkdir()
    (root / "data").mkdir()
    app = create_app(
        host="127.0.0.1",
        root=root,
        config_path=root / "configs" / "local.yaml",
        env_path=root / ".env",
        data_dir=root / "data",
        default_lang="en",
    )
    client = TestClient(app)
    ensure_gui_password_and_login(client, root / "data")
    return client


@respx.mock
def test_tickers_partial_200_no_invented_prices_on_failure(gui_client: TestClient) -> None:
    respx.get(_KUCOIN_ALL).mock(return_value=httpx.Response(500, text="err"))
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.get("/partials/tickers")
    assert r.status_code == 200
    assert r.text.count("—") >= 3
    assert "sp-ticker-pill" in r.text
    # No plausible invented spot quotes (comma-thousands or long decimals).
    assert not re.search(r"sp-ticker-price[^>]*>\s*\d{2,3},\d{3}", r.text)
    assert not re.search(r"sp-ticker-chg", r.text)
