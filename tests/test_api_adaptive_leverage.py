"""Listen to MyTraderBot adaptive leverage / risk from /ext payload fields."""

from __future__ import annotations

from signalpilot.risk.api_leverage import resolve_execution_leverage
from signalpilot.signals.models import normalize_signal


def test_normalize_parses_adaptive_futures_fields():
    raw = {
        "id": "f1",
        "symbol": "ETHUSDT",
        "side": "long",
        "entry": 2000.0,
        "sl": 1900.0,
        "initial_sl": 1900.0,
        "market_type": "perpetual",
        "leverage": 3,
        "leverage_mode": "adaptive",
        "adaptive_sizing": True,
        "suggested_leverage": 3,
        "min_liq_distance_pct": 10.0,
        "account_risk_pct": 0.75,
        "tps": [{"price": 2200.0}],
        "status": "open",
        "futures_sizing": {
            "adaptive": True,
            "leverage": 3,
            "suggested_leverage": 3,
            "min_liq_distance_pct": 10.0,
        },
    }
    sig = normalize_signal(raw)
    assert sig is not None
    assert sig.market_type == "usdt_swap"
    assert sig.leverage_mode == "adaptive"
    assert sig.adaptive_sizing is True
    assert sig.suggested_leverage == 3
    assert sig.min_liq_distance_pct == 10.0
    assert sig.account_risk_pct == 0.75


def test_follow_api_uses_suggested_leverage_not_fixed_yaml():
    sig = normalize_signal(
        {
            "id": "f2",
            "symbol": "BTCUSDT",
            "side": "long",
            "entry": 100.0,
            "sl": 95.0,
            "market_type": "usdt_swap",
            "leverage": 2,
            "suggested_leverage": 4,
            "leverage_mode": "adaptive",
            "adaptive_sizing": True,
            "account_risk_pct": 1.0,
            "tps": [{"price": 110.0}],
            "status": "open",
        }
    )
    assert sig is not None
    lev, src = resolve_execution_leverage(
        sig,
        config_leverage=5,  # old fixed 5/8 style local default
        follow_api=True,
        exchange_market_type="usdt_swap",
        max_leverage=5,
    )
    assert lev == 4
    assert src == "api"


def test_missing_api_leverage_falls_back_to_config():
    sig = normalize_signal(
        {
            "id": "f3",
            "symbol": "BTCUSDT",
            "side": "long",
            "entry": 100.0,
            "sl": 95.0,
            "market_type": "usdt_swap",
            "account_risk_pct": 1.0,
            "tps": [{"price": 110.0}],
            "status": "open",
        }
    )
    assert sig is not None
    lev, src = resolve_execution_leverage(
        sig, config_leverage=2, follow_api=True, exchange_market_type="usdt_swap"
    )
    assert lev == 2
    assert src == "config"


def test_spot_signal_forces_leverage_one():
    sig = normalize_signal(
        {
            "id": "s1",
            "symbol": "BTCUSDT",
            "side": "long",
            "entry": 100.0,
            "sl": 95.0,
            "market_type": "spot",
            "leverage": 5,
            "suggested_leverage": 5,
            "tps": [{"price": 110.0}],
            "status": "open",
        }
    )
    assert sig is not None
    lev, src = resolve_execution_leverage(
        sig, config_leverage=3, follow_api=True, exchange_market_type="spot"
    )
    assert lev == 1
    assert src == "spot_force"


def test_min_liq_distance_blocks_when_too_tight():
    from signalpilot.risk.liquidation import entry_blocked_by_liquidation

    # High leverage + tight API floor should block even if stop is outside liq.
    blocked = entry_blocked_by_liquidation(
        market_type="usdt_swap",
        margin_mode="isolated",
        side="long",
        entry=100.0,
        stop=90.0,
        leverage=10,
        fee_pct_per_side=0.0005,
        min_liq_distance_pct=50.0,
    )
    assert blocked is True


def test_min_liq_distance_allows_when_comfortable():
    from signalpilot.risk.liquidation import entry_blocked_by_liquidation

    blocked = entry_blocked_by_liquidation(
        market_type="usdt_swap",
        margin_mode="isolated",
        side="long",
        entry=100.0,
        stop=95.0,
        leverage=2,
        fee_pct_per_side=0.0005,
        min_liq_distance_pct=10.0,
    )
    assert blocked is False
