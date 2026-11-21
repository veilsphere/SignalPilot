"""Venue capability table covers new exchanges."""

from __future__ import annotations

from signalpilot.exchange.capabilities import (
    CCXT_VENUES,
    NATIVE_VENUES,
    SUPPORTED_VENUES,
    get_capabilities,
)


def test_new_venues_present() -> None:
    for venue in ("lbank", "toobit", "bitunix", "mexc", "xt", "weex"):
        assert venue in SUPPORTED_VENUES
        caps = get_capabilities(venue)
        assert caps.venue == venue


def test_bitunix_is_native_not_ccxt() -> None:
    assert "bitunix" in NATIVE_VENUES
    assert "bitunix" not in CCXT_VENUES
    caps = get_capabilities("bitunix")
    assert caps.spot is True
    assert caps.usdt_swap is True
    assert caps.reduce_only is True
    assert caps.set_leverage is True
    assert caps.sandbox_supported is False
    assert caps.client_order_id is True  # futures clientId; spot still lacks it


def test_weex_sandbox_flag_false_despite_ccxt_has() -> None:
    # Production safety: ccxt test URLs equal prod for weex.
    assert get_capabilities("weex").sandbox_supported is False


def test_lbank_spot_only() -> None:
    caps = get_capabilities("lbank")
    assert caps.usdt_swap is False
    assert caps.sandbox_supported is False
    assert "institutional" in caps.notes.lower()
