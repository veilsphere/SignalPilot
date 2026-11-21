"""Build the right adapter for config.mode + exchange.name."""

from __future__ import annotations

from typing import Any, Literal

from signalpilot.config import AppConfig, Mode
from signalpilot.exchange.adapter import ExchangeError, SandboxUnsupportedError
from signalpilot.exchange.bitunix import BitunixAdapter
from signalpilot.exchange.bitunix_futures import BitunixFuturesAdapter
from signalpilot.exchange.capabilities import NATIVE_VENUES, get_capabilities
from signalpilot.exchange.ccxt_adapter import CcxtExchangeAdapter
from signalpilot.exchange.paper import PaperBroker
from signalpilot.secrets import Secrets


def create_adapter(config: AppConfig, secrets: Secrets) -> Any:
    """Return a connected-ready adapter (caller invokes ``connect()``)."""
    venue = config.exchange.name
    mode = config.mode

    if mode == Mode.paper:
        return PaperBroker(
            starting_balance_usdt=config.paper.starting_balance_usdt,
            max_slippage_pct=config.entry.max_slippage_pct,
            underlying_venue=venue,
        )

    caps = get_capabilities(venue)
    if mode == Mode.testnet and not caps.sandbox_supported:
        raise SandboxUnsupportedError(
            f"{venue} has no verified distinct sandbox; refusing testnet"
        )

    if venue in NATIVE_VENUES:
        if venue == "bitunix":
            live_or_test: Literal["testnet", "live"] = (
                "live" if mode == Mode.live else "testnet"
            )
            if config.exchange.market_type == "usdt_swap":
                return BitunixFuturesAdapter(
                    api_key=secrets.exchange_api_key,
                    api_secret=secrets.exchange_api_secret,
                    mode=live_or_test,
                )
            if config.exchange.market_type == "spot":
                return BitunixAdapter(
                    api_key=secrets.exchange_api_key,
                    api_secret=secrets.exchange_api_secret,
                    mode=live_or_test,
                )
            raise ExchangeError(
                f"Bitunix unsupported market_type={config.exchange.market_type}"
            )
        raise ExchangeError(f"Native venue not implemented: {venue}")

    live_or_test: Literal["testnet", "live"] = "live" if mode == Mode.live else "testnet"
    return CcxtExchangeAdapter(
        venue=venue,
        mode=live_or_test,
        secrets=secrets,
        market_type=config.exchange.market_type,
        confirm_no_withdrawal=config.exchange.i_confirm_no_withdrawal_permission,
    )
