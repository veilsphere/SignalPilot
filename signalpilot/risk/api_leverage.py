"""Resolve execution leverage from MyTraderBot API fields (follow_api).

Pilot must *listen* to floating/adaptive leverage published on /ext/signals
rather than only the local YAML ``leverage: 5`` (or fixed 5/8 caps).

Fail-closed rules:
- Spot signals → leverage 1 (never apply swap leverage on spot books).
- Missing / invalid API leverage → fall back to local config.leverage.
- Always clamp to [1, max_leverage] (default max 5; optional config override).
"""

from __future__ import annotations

from typing import Any

from signalpilot.signals.models import NormalizedSignal


DEFAULT_MAX_API_LEVERAGE = 5


def _as_int_lev(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return None
    if v < 1:
        return None
    return v


def resolve_execution_leverage(
    signal: NormalizedSignal,
    *,
    config_leverage: int = 1,
    follow_api: bool = False,
    max_leverage: int = DEFAULT_MAX_API_LEVERAGE,
    exchange_market_type: str | None = None,
) -> tuple[int, str]:
    """Return ``(leverage, source)`` where source is api|config|spot_force.

    When ``follow_api`` is on, prefer in order:
    1. ``signal.suggested_leverage`` / ``futures_sizing.suggested_leverage``
    2. ``signal.leverage``
    then clamp to ``max_leverage``. If API fields are missing, use config.
    """
    cfg = max(1, int(config_leverage or 1))
    cap = max(1, int(max_leverage or DEFAULT_MAX_API_LEVERAGE))

    mt = (signal.market_type or "").strip().lower()
    if not mt and exchange_market_type:
        # No signal market_type → treat as matching the exchange book.
        mt = str(exchange_market_type).strip().lower()

    if mt == "spot" or (exchange_market_type == "spot" and mt not in ("usdt_swap",)):
        # Spot venue / spot signal: never float swap leverage.
        if mt == "spot":
            return 1, "spot_force"

    if not follow_api:
        return min(cfg, cap) if mt == "usdt_swap" else cfg, "config"

    api_lev = None
    # Prefer suggested (adaptive) then explicit leverage.
    for candidate in (
        signal.suggested_leverage,
        (signal.futures_sizing or {}).get("suggested_leverage") if signal.futures_sizing else None,
        (signal.futures_sizing or {}).get("leverage") if signal.futures_sizing else None,
        signal.leverage,
    ):
        api_lev = _as_int_lev(candidate)
        if api_lev is not None:
            break

    if api_lev is None:
        return min(cfg, cap), "config"

    return max(1, min(api_lev, cap)), "api"
