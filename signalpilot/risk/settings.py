"""Env-driven risk-sizing settings (SIGNALPILOT_* prefix).

    SIGNALPILOT_DEFAULT_RISK_PCT        fallback account risk %  (default 1.0)
    SIGNALPILOT_MIN_RISK_PCT            lower clamp              (default 0.25)
    SIGNALPILOT_MAX_RISK_PCT            upper clamp              (default 2.0)
    SIGNALPILOT_RISK_OVERRIDES          "132:0.5,138:1.5" strategy_id -> account risk %
    SIGNALPILOT_MAX_TOTAL_OPEN_RISK_PCT cap on summed open risk  (default 6.0)
    SIGNALPILOT_FEE_PCT_PER_SIDE        taker fee per side in %  (default 0.1)
    SIGNALPILOT_SLIPPAGE_PCT            slippage in %            (default 0.05)
    SIGNALPILOT_BUMP_TO_MIN_LOT         snap small sizes up to min lot (default off)

Malformed values fail fast (ConfigError) rather than silently trading with a
risk number the operator did not intend.
"""

from __future__ import annotations

import math

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from signalpilot.config import ConfigError


def normalize_strategy_key(value: object) -> str:
    """'0132', ' 132 ', 132 -> '132'; non-numeric ids (slugs) are only stripped."""
    text = str(value).strip()
    try:
        return str(int(text))
    except ValueError:
        return text


def parse_risk_overrides(text: str | None) -> dict[str, float]:
    """Parse ``"132:0.5,148:0.5"``. Raises ValueError on any malformed/duplicate entry."""
    out: dict[str, float] = {}
    if text is None or not str(text).strip():
        return out
    for chunk in str(text).split(","):
        item = chunk.strip()
        if not item:
            continue
        key, sep, val = item.partition(":")
        key = key.strip()
        if not sep or not key or not val.strip():
            raise ValueError(f"bad override entry {item!r} (expected 'strategy_id:risk_pct')")
        try:
            pct = float(val)
        except ValueError as exc:
            raise ValueError(f"bad override value in {item!r}") from exc
        if not math.isfinite(pct) or pct <= 0:
            raise ValueError(f"override risk must be a finite number > 0: {item!r}")
        norm = normalize_strategy_key(key)
        if norm in out:
            raise ValueError(f"duplicate override for strategy {norm!r}")
        out[norm] = pct
    return out


class RiskSizingSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SIGNALPILOT_",
        extra="ignore",
        frozen=True,
    )

    default_risk_pct: float = Field(default=1.0, gt=0.0, le=100.0)
    min_risk_pct: float = Field(default=0.25, gt=0.0, le=100.0)
    max_risk_pct: float = Field(default=2.0, gt=0.0, le=100.0)
    risk_overrides: str = ""
    max_total_open_risk_pct: float = Field(default=6.0, gt=0.0, le=100.0)
    fee_pct_per_side: float = Field(default=0.1, ge=0.0, lt=50.0)
    slippage_pct: float = Field(default=0.05, ge=0.0, lt=50.0)
    bump_to_min_lot: bool = False

    @field_validator("risk_overrides")
    @classmethod
    def _validate_overrides(cls, value: str) -> str:
        parse_risk_overrides(value)  # fail fast
        return value

    @model_validator(mode="after")
    def _check_bounds(self) -> RiskSizingSettings:
        if self.min_risk_pct > self.max_risk_pct:
            raise ValueError("SIGNALPILOT_MIN_RISK_PCT must be <= SIGNALPILOT_MAX_RISK_PCT")
        return self

    @property
    def overrides(self) -> dict[str, float]:
        return parse_risk_overrides(self.risk_overrides)

    @property
    def round_trip_cost_pct(self) -> float:
        """Entry fee + exit fee + slippage, in percent of notional."""
        return 2.0 * self.fee_pct_per_side + self.slippage_pct


def describe_risk_settings(settings: RiskSizingSettings) -> str:
    """One-line startup summary. Only risk numbers and strategy ids - nothing secret."""
    overrides = ",".join(f"{k}:{v:g}" for k, v in settings.overrides.items()) or "none"
    return (
        f"risk sizing: overrides={overrides} default={settings.default_risk_pct:g}% "
        f"clamp=[{settings.min_risk_pct:g},{settings.max_risk_pct:g}]% "
        f"max_total_open_risk={settings.max_total_open_risk_pct:g}%"
    )


def describe_binding_risk_caps(
    settings: RiskSizingSettings,
    *,
    sizing_risk_pct: float | None = None,
    max_portfolio_risk_pct: float | None = None,
    follow_api: bool = False,
) -> str:
    """Env vs YAML binding ceilings (follow_api tightens per-trade from sizing.risk_pct)."""
    per_trade_env = settings.max_risk_pct
    per_trade_bind = per_trade_env
    if follow_api and sizing_risk_pct is not None and sizing_risk_pct > 0:
        per_trade_bind = min(per_trade_env, sizing_risk_pct)
    total_env = settings.max_total_open_risk_pct
    total_bind = total_env
    if max_portfolio_risk_pct is not None and max_portfolio_risk_pct < total_env:
        total_bind = max_portfolio_risk_pct
    sizing_s = sizing_risk_pct if sizing_risk_pct is not None else "n/a"
    port_s = max_portfolio_risk_pct if max_portfolio_risk_pct is not None else "n/a"
    return (
        f"risk binding caps: per_trade env={per_trade_env:g}% yaml_sizing={sizing_s} "
        f"binding={per_trade_bind:g}% | total_open env={total_env:g}% "
        f"yaml_max_portfolio={port_s} "
        f"binding={total_bind:g}%"
    )


def load_risk_settings(**overrides: object) -> RiskSizingSettings:
    """Read SIGNALPILOT_* env. Keyword args take priority (used by tests)."""
    try:
        return RiskSizingSettings(**overrides)  # type: ignore[arg-type]
    except Exception as exc:  # pydantic ValidationError
        raise ConfigError(f"Invalid risk sizing settings: {exc}") from exc
