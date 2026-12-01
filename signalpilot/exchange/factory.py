"""Build the right adapter for config.mode + exchange.name."""

from __future__ import annotations

from typing import Any, Literal

from signalpilot.config import AppConfig, Mode
from signalpilot.exchange.adapter import ExchangeError, SandboxUnsupportedError
from signalpilot.exchange.bitunix import BitunixAdapter
from signalpilot.exchange.bitunix_futures import BitunixFuturesAdapter
from signalpilot.exchange.capabilities import NATIVE_VENUES, get_capabilities
from signalpilot.exchange.ccxt_adapter import CcxtExchangeAdapter
from signalpilot.exchange.kucoin import KuCoinAdapter
from signalpilot.exchange.paper import PaperBroker
from signalpilot.exchange.shadow import BacktestBroker, ShadowExchangeWrapper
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

    if mode == Mode.backtest:
        return BacktestBroker(underlying_venue=venue)

    caps = get_capabilities(venue)
    if mode == Mode.testnet and not caps.sandbox_supported:
        raise SandboxUnsupportedError(
            f"{venue} has no verified distinct sandbox; refusing testnet"
        )
    if mode == Mode.shadow and not caps.sandbox_supported:
        paper = PaperBroker(
            starting_balance_usdt=config.paper.starting_balance_usdt,
            max_slippage_pct=config.entry.max_slippage_pct,
            underlying_venue=venue,
        )
        return ShadowExchangeWrapper(paper)

    if mode == Mode.live:
        live_or_test: Literal["testnet", "live"] = "live"
    elif mode == Mode.testnet:
        live_or_test = "testnet"
    else:
        # shadow: prefer testnet URLs when available
        live_or_test = "testnet"

    if venue in NATIVE_VENUES:
        if venue == "bitunix":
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

    inner: Any
    if venue == "kucoin" and config.exchange.use_native_kucoin:
        inner = KuCoinAdapter(
            api_key=secrets.exchange_api_key,
            api_secret=secrets.exchange_api_secret,
            passphrase=secrets.exchange_passphrase,
            mode=live_or_test,
            market_type=config.exchange.market_type,
            default_leverage=config.leverage,
            default_margin_mode=config.margin_mode,
        )
    else:
        inner = CcxtExchangeAdapter(
            venue=venue,
            mode=live_or_test,
            secrets=secrets,
            market_type=config.exchange.market_type,
            confirm_no_withdrawal=config.exchange.i_confirm_no_withdrawal_permission,
        )

    if mode == Mode.shadow:
        return ShadowExchangeWrapper(inner)
    return inner
