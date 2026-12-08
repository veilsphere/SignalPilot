"""Cross-field config consistency checks (startup and doctor)."""

from __future__ import annotations

from signalpilot.config import AppConfig
from signalpilot.risk.settings import load_risk_settings

_VENUE_MAX_LEVERAGE: dict[str, int] = {"kucoin": 100, "binance": 125, "bybit": 100}


def collect_config_issues(cfg: AppConfig) -> list[str]:
    issues: list[str] = []
    if cfg.leverage < 1:
        issues.append("leverage must be >= 1")
    venue_max = _VENUE_MAX_LEVERAGE.get(str(cfg.exchange.name).lower())
    if venue_max is not None and cfg.leverage > venue_max:
        issues.append(
            f"leverage {cfg.leverage} exceeds typical {cfg.exchange.name} max {venue_max}"
        )
    rs = load_risk_settings()
    if rs.default_risk_pct <= 0 or rs.max_risk_pct <= 0:
        issues.append("risk settings default_risk_pct / max_risk_pct must be > 0")
    if cfg.sizing.mode == "risk_pct" and cfg.sizing.risk_pct <= 0:
        issues.append("sizing.risk_pct must be > 0 when mode=risk_pct")
    unfilled = int(cfg.entry.unfilled_timeout_seconds or 0)
    poll = int(cfg.signals.poll_interval_seconds)
    if unfilled > 0 and unfilled < poll:
        issues.append(
            f"entry.unfilled_timeout_seconds ({unfilled}) < signals.poll_interval_seconds ({poll})"
        )
    if int(cfg.execution.fill_check_interval_seconds) < 10:
        issues.append("execution.fill_check_interval_seconds must be >= 10")
    rec = int(cfg.reconciler.interval_seconds)
    if rec < 30:
        issues.append(f"reconciler.interval_seconds ({rec}) < 30s minimum")
    if cfg.safety.stop_distance_min_pct >= cfg.safety.stop_distance_max_pct:
        issues.append("safety.stop_distance_min_pct must be < stop_distance_max_pct")
    if cfg.safety.stop_distance_min_pct >= cfg.safety.stop_distance_max_pct_usdt_swap:
        issues.append(
            "safety.stop_distance_min_pct must be < stop_distance_max_pct_usdt_swap"
        )
    adverse_r = float(cfg.entry.max_adverse_r)
    if adverse_r < 0.0 or adverse_r > 0.25:
        issues.append("entry.max_adverse_r must be between 0 and 0.25 inclusive")
    return issues


def validate_config_or_raise(cfg: AppConfig) -> None:
    from signalpilot.config import ConfigError

    if not cfg.safety.validate_at_startup:
        return
    issues = collect_config_issues(cfg)
    if issues:
        raise ConfigError("Invalid config: " + "; ".join(issues))