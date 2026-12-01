"""Per-venue feature flags.

Static table is conservative. Runtime CCXT ``exchange.has`` can only *narrow*
capabilities further (never invent support). Sandbox is only trusted when the
test URL set differs from production.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

VenueName = Literal[
    "binance",
    "bybit",
    "okx",
    "bitget",
    "kucoin",
    "gate",
    "lbank",
    "toobit",
    "bitunix",
    "mexc",
    "xt",
    "weex",
]

SUPPORTED_VENUES: tuple[VenueName, ...] = (
    "binance",
    "bybit",
    "okx",
    "bitget",
    "kucoin",
    "gate",
    "lbank",
    "toobit",
    "bitunix",
    "mexc",
    "xt",
    "weex",
)

# Venues implemented via installed ccxt (verified against ccxt.exchanges).
CCXT_VENUES: frozenset[str] = frozenset(
    {
        "binance",
        "bybit",
        "okx",
        "bitget",
        "kucoin",
        "gate",
        "lbank",
        "toobit",
        "mexc",
        "xt",
        "weex",
    }
)

# Native REST (not in ccxt.exchanges as of ccxt 4.5.93).
NATIVE_VENUES: frozenset[str] = frozenset({"bitunix"})


@dataclass(frozen=True)
class VenueCapabilities:
    venue: VenueName
    spot: bool = True
    usdt_swap: bool = False
    sandbox_supported: bool = False
    set_leverage: bool = False
    set_margin_mode: bool = False
    set_position_mode: bool = False
    fetch_positions: bool = False
    reduce_only: bool = False
    attached_sl_tp: bool = False
    native_oco_or_bracket: bool = False
    fetch_api_permissions: bool = False
    client_order_id: bool = True
    notes: str = ""


# Conservative defaults researched from ccxt.has (4.5.93) + Bitunix official spot docs.
# Anything not verified is left False.
DEFAULT_CAPABILITIES: dict[VenueName, VenueCapabilities] = {
    "binance": VenueCapabilities(
        venue="binance",
        usdt_swap=True,
        sandbox_supported=True,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        reduce_only=True,
        attached_sl_tp=True,
        fetch_api_permissions=True,
        notes="IP whitelist + trade-only keys recommended.",
    ),
    "bybit": VenueCapabilities(
        venue="bybit",
        usdt_swap=True,
        sandbox_supported=True,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        reduce_only=True,
        attached_sl_tp=True,
        notes="Demo/sandbox via ccxt; prefer trade-only keys.",
    ),
    "okx": VenueCapabilities(
        venue="okx",
        usdt_swap=True,
        sandbox_supported=True,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        reduce_only=True,
        attached_sl_tp=True,
        notes="Requires passphrase.",
    ),
    "bitget": VenueCapabilities(
        venue="bitget",
        usdt_swap=True,
        sandbox_supported=True,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        reduce_only=True,
        notes="Requires passphrase.",
    ),
    "kucoin": VenueCapabilities(
        venue="kucoin",
        usdt_swap=True,
        sandbox_supported=True,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        reduce_only=True,
        notes=(
            "Requires passphrase. Native REST supports USDT-M; reduceOnly on add-order verified. "
            "Classic accounts hold USDT in the futures wallet for USDT-M."
        ),
    ),
    "gate": VenueCapabilities(
        venue="gate",
        usdt_swap=True,
        sandbox_supported=True,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        reduce_only=True,
    ),
    "lbank": VenueCapabilities(
        venue="lbank",
        usdt_swap=False,
        sandbox_supported=False,
        set_leverage=False,
        fetch_positions=False,
        reduce_only=False,
        attached_sl_tp=False,
        notes=(
            # Official docs still online: https://www.lbank.com/docs/
            # Contract API docs: https://www.lbank.com/docs/contract.html
            # ccxt class: https://github.com/ccxt/ccxt/blob/master/python/ccxt/lbank.py
            # Retail/public API access: DISCONTINUED — institutional partners only;
            # LBank support (Oct 2025) via
            # https://github.com/LBank-exchange/lbank-official-api-docs/issues/34
            # SignalPilot keeps the ccxt spot path for existing institutional keys only.
            # usdt_swap refused: ccxt.has.swap is None / createReduceOnlyOrder False.
            "ccxt spot only; no distinct sandbox. "
            "Retail API access discontinued (institutional-only per LBank support "
            "issue #34); docs remain online but do not reflect the restriction. "
            "Futures not enabled in SignalPilot (ccxt swap/reduceOnly unverified)."
        ),
    ),
    "toobit": VenueCapabilities(
        venue="toobit",
        usdt_swap=True,
        sandbox_supported=False,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        # Verified: ccxt create_order maps params.reduceOnly → BUY_CLOSE/SELL_CLOSE
        # https://github.com/ccxt/ccxt/blob/master/python/ccxt/toobit.py
        # Official API: https://api-docs.toobit.com/
        reduce_only=True,
        # Standalone stop via create_order stopPrice/triggerPrice (not createStopLossOrder).
        attached_sl_tp=True,
        notes=(
            "USDT-M swap via ccxt; reduceOnly→BUY_CLOSE/SELL_CLOSE verified in ccxt source. "
            "No distinct sandbox. Docs: https://api-docs.toobit.com/"
        ),
    ),
    "bitunix": VenueCapabilities(
        venue="bitunix",
        usdt_swap=True,
        sandbox_supported=False,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        # Futures place_order documents reduceOnly + clientId; spot does not.
        # https://www.bitunix.com/api-docs/futures/trade/place_order.html
        reduce_only=True,
        attached_sl_tp=True,
        client_order_id=True,  # futures clientId; spot place_order still lacks it
        notes=(
            "Native REST: spot (openapi.bitunix.com) + USDT-M futures "
            "(fapi.bitunix.com). Futures docs: https://openapidoc.bitunix.com "
            "and https://www.bitunix.com/api-docs/futures/. "
            "Spot place_order still has no clientOrderId. No sandbox."
        ),
    ),
    "mexc": VenueCapabilities(
        venue="mexc",
        usdt_swap=True,
        sandbox_supported=False,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        # Verified: params.reduceOnly on contract create_order
        # https://github.com/ccxt/ccxt/blob/master/python/ccxt/mexc.py
        # Official: https://www.mexc.com/api-docs/futures/integration-guide
        # has.createReduceOnlyOrder=True, createStopOrder=True
        reduce_only=True,
        attached_sl_tp=True,
        notes=(
            "USDT-M swap via ccxt; reduceOnly + triggerPrice verified in mexc.py. "
            "No distinct sandbox. Spot+contract docs on mexc.com/api-docs."
        ),
    ),
    "xt": VenueCapabilities(
        venue="xt",
        usdt_swap=True,
        sandbox_supported=False,
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        # Verified: params.reduceOnly flips positionSide; stopLoss/takeProfit/triggerPrice
        # https://github.com/ccxt/ccxt/blob/master/python/ccxt/xt.py
        # Official: https://doc.xt.com/ ; https://github.com/xtpub/api-doc
        reduce_only=True,
        attached_sl_tp=True,
        notes=(
            "USDT-M linear via fapi.xt.com (ccxt); reduceOnly verified in xt.py. "
            "No distinct sandbox."
        ),
    ),
    "weex": VenueCapabilities(
        venue="weex",
        usdt_swap=True,
        sandbox_supported=False,  # ccxt has.sandbox=True but test URLs == production
        set_leverage=True,
        set_margin_mode=True,
        fetch_positions=True,
        # Verified: params.reduceOnly; createStopLossOrder/createTakeProfitOrder True
        # https://github.com/ccxt/ccxt/blob/master/python/ccxt/weex.py
        # Official: https://www.weex.com/api-doc
        reduce_only=True,
        attached_sl_tp=True,
        notes=(
            "USDT-M via api-contract.weex.com; reduceOnly + stopLossPrice verified. "
            "ccxt sandbox URLs equal prod — SignalPilot refuses testnet."
        ),
    ),
}


def get_capabilities(venue: VenueName | str) -> VenueCapabilities:
    key = str(venue).lower()
    if key not in DEFAULT_CAPABILITIES:
        raise KeyError(f"Unknown venue: {venue}")
    return DEFAULT_CAPABILITIES[key]


def sandbox_urls_are_distinct(urls: dict[str, Any] | None) -> bool:
    """True only when ``urls['test']`` exists and differs from production ``urls['api']``."""
    if not urls:
        return False
    test = urls.get("test")
    api = urls.get("api")
    if not test:
        return False
    return bool(test != api)
