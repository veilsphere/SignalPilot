"""Shared helpers for the opt-in follow-the-API execution mode."""

from __future__ import annotations

from typing import Any

from signalpilot.config import AppConfig, SignalsFilterConfig

# Operator-initiated emergencies still block entries when follow_api is on.
_OPERATOR_EMERGENCY_REASONS = frozenset(
    {
        "operator_pause_l1",
        "dashboard_l2",
        "dashboard_l3",
        "telegram_pause",
        "telegram_emergency",
        "circuit_breaker_tripped",
    }
)
# API-directed emergency is obedience to the API, not a local extra gate.
_API_EMERGENCY_REASONS = frozenset({"signal_emergency"})
_OPERATOR_EMERGENCY_PREFIXES = ("operator_", "dashboard_", "telegram_")


def follow_api_enabled(config: AppConfig | SignalsFilterConfig | None) -> bool:
    if config is None:
        return False
    if isinstance(config, AppConfig):
        return bool(config.signals.follow_api)
    return bool(getattr(config, "follow_api", False))


def is_binding_emergency_reason(reason: str | None) -> bool:
    """True when an emergency must still block entries under follow_api."""
    text = str(reason or "").strip().lower()
    if not text:
        return False
    if text in _OPERATOR_EMERGENCY_REASONS or text in _API_EMERGENCY_REASONS:
        return True
    return text.startswith(_OPERATOR_EMERGENCY_PREFIXES)


def is_operator_kill_reason(reason: Any) -> bool:
    """True when the kill switch was turned on by the operator."""
    if reason is None:
        return False
    value = reason.value if hasattr(reason, "value") else reason
    return str(value).strip().lower() == "manual"

# Local metadata skips that follow-API bypasses. Sticky rows with these reasons
# must be re-evaluated once follow_api is on (same payload, e.g. too_old).
# symbol_denied, site_paper, and signal_inactive stay sticky.
_FOLLOW_API_RECHECK_SKIPS = frozenset(
    {
        "too_old",
        "side_unknown",
        "strategy_not_allowed",
        "strategy_denied",
        "strategy_id_not_allowed",
        "symbol_not_allowed",
        "side_not_allowed",
        "score_below_min",
        "site_win_rate_below_min",
        "site_trades_below_min",
        "site_profit_factor_below_min",
        "missing_sl",
        "missing_tp",
    }
)


def should_recheck_skip_under_follow_api(reason: str | None) -> bool:
    """True when a sticky skip should be retried because follow_api bypasses it."""
    return str(reason or "") in _FOLLOW_API_RECHECK_SKIPS

