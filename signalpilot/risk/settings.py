"""Env-driven risk-sizing settings (SIGNALPILOT_* prefix).

    SIGNALPILOT_DEFAULT_RISK_PCT        fallback account risk %  (default 1.0)
    SIGNALPILOT_MIN_RISK_PCT            lower clamp              (default 0.25)
    SIGNALPILOT_MAX_RISK_PCT            upper clamp              (default 2.0)
    SIGNALPILOT_RISK_OVERRIDES          "132:0.5,138:1.5" strategy_id -> account risk %
    SIGNALPILOT_MAX_TOTAL_OPEN_RISK_PCT cap on summed open risk  (default 6.0)
    SIGNALPILOT_FEE_PCT_PER_SIDE        taker fee per side in %  (default 0.1)
    SIGNALPILOT_SLIPPAGE_PCT            slippage in %            (default 0.05)
    SIGNALPILOT_BUMP_TO_MIN_LOT         snap small sizes up to min lot (default off)
    SIGNALPILOT_HARD_MAX_RISK_PCT       user hard ceiling per trade (never exceeded)
    SIGNALPILOT_REDUCE_TO_FIT           paper-only opt-in to shrink size to remaining cap

Malformed values fail fast (ConfigError) rather than silently trading with a
risk number the operator did not intend.
"""

from __future__ import annotations

import math
from typing import Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from signalpilot.config import ConfigError

# Schema version for env + YAML risk policy. Bump only with a migration helper.
RISK_SETTINGS_SCHEMA_VERSION = 2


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
    # User hard ceiling per trade. Independent of follow_api. Defaults to max_risk_pct.
    hard_max_risk_pct: float | None = Field(default=None, gt=0.0, le=100.0)
    config_version: int = Field(default=RISK_SETTINGS_SCHEMA_VERSION, ge=1)
    # Paper-only opt-in; live/testnet must keep this false.
    reduce_to_fit: bool = False

    @field_validator("risk_overrides")
    @classmethod
    def _validate_overrides(cls, value: str) -> str:
        parse_risk_overrides(value)  # fail fast
        return value

    @model_validator(mode="after")
    def _check_bounds(self) -> RiskSizingSettings:
        if self.min_risk_pct > self.max_risk_pct:
            raise ValueError("SIGNALPILOT_MIN_RISK_PCT must be <= SIGNALPILOT_MAX_RISK_PCT")
        hard = self.hard_max_risk_pct
        if hard is not None and (not math.isfinite(hard) or hard <= 0):
            raise ValueError("SIGNALPILOT_HARD_MAX_RISK_PCT must be a finite number > 0")
        return self

    @property
    def user_hard_ceiling_pct(self) -> float:
        """Per-trade ceiling that follow_api cannot raise."""
        hard = self.hard_max_risk_pct if self.hard_max_risk_pct is not None else self.max_risk_pct
        return min(float(hard), float(self.max_risk_pct))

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
        f"hard_max={settings.user_hard_ceiling_pct:g}% "
        f"max_total_open_risk={settings.max_total_open_risk_pct:g}% "
        f"config_version={settings.config_version}"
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


def _finite_positive(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def resolve_percent_or_fraction(
    *,
    pct: object = None,
    frac: object = None,
    pct_provided: bool | None = None,
    frac_provided: bool | None = None,
) -> tuple[float | None, str | None]:
    """Resolve account risk as percent. 0.5% == 0.005 fraction.

    Missing both → ``(None, None)`` so the caller may apply a default.
    Explicit zero, negative, non-finite, or malformed values are rejected.
    If both are provided and disagree, reject with a clear conflict reason.
    """
    pct_given = bool(pct_provided) if pct_provided is not None else pct is not None
    frac_given = bool(frac_provided) if frac_provided is not None else frac is not None
    if not pct_given and not frac_given:
        return None, None

    pct_val: float | None = None
    frac_val: float | None = None
    if pct_given:
        pct_val = _finite_positive(pct)
        if pct_val is None:
            return None, "invalid_account_risk"
        if pct_val > 100.0:
            return None, "invalid_account_risk"
    if frac_given:
        frac_val = _finite_positive(frac)
        if frac_val is None:
            return None, "invalid_account_risk"
        # Fractions are strictly below 1 (1.0 would be 100% only if stored as pct).
        if frac_val >= 1.0:
            return None, "invalid_account_risk"
        # Values >= 0.1 look like percentage points stored in the frac field.
        if frac_val >= 0.1:
            return None, "invalid_account_risk"

    if pct_val is not None and frac_val is not None:
        expected = frac_val * 100.0
        tol = max(1e-6, abs(expected) * 1e-4, abs(pct_val) * 1e-4)
        if abs(pct_val - expected) > tol:
            return None, "account_risk_pct_frac_conflict"
        return pct_val, None
    if frac_val is not None:
        return frac_val * 100.0, None
    return pct_val, None


def migrate_risk_settings_diff(
    old: dict[str, Any] | None,
    new: dict[str, Any] | None,
) -> dict[str, Any]:
    """Describe a settings migration. Never reports a silent risk expansion as applied."""
    before = dict(old or {})
    after = dict(new or {})
    keys = (
        "default_risk_pct",
        "min_risk_pct",
        "max_risk_pct",
        "hard_max_risk_pct",
        "max_total_open_risk_pct",
        "max_portfolio_risk_pct",
        "risk_pct",
        "reduce_to_fit",
        "config_version",
        "bump_to_min_lot",
    )
    changes: list[dict[str, Any]] = []
    expands = False
    for key in keys:
        if key not in before and key not in after:
            continue
        prev = before.get(key)
        nxt = after.get(key)
        if prev == nxt:
            continue
        changes.append({"key": key, "from": prev, "to": nxt})
        if key in {
            "default_risk_pct",
            "max_risk_pct",
            "hard_max_risk_pct",
            "max_total_open_risk_pct",
            "max_portfolio_risk_pct",
            "risk_pct",
        }:
            try:
                if prev is not None and nxt is not None and float(nxt) > float(prev) + 1e-12:
                    expands = True
            except (TypeError, ValueError):
                expands = True
        if key == "reduce_to_fit" and bool(nxt) and not bool(prev):
            expands = True
        if key == "bump_to_min_lot" and bool(nxt) and not bool(prev):
            expands = True
    from_ver = int(before.get("config_version") or 1)
    to_ver = int(after.get("config_version") or RISK_SETTINGS_SCHEMA_VERSION)
    requires_review = expands or (from_ver < to_ver and bool(detect_legacy_risk_conflict(before)))
    return {
        "from_version": from_ver,
        "to_version": to_ver,
        "changes": changes,
        "expands_risk": expands,
        "requires_review": requires_review,
        "applied": not expands,
    }


def detect_legacy_risk_conflict(raw: dict[str, Any] | None) -> list[str]:
    """Flag legacy policy that would expand risk or disagree with the hard ceiling."""
    data = dict(raw or {})
    risk = data.get("risk") if isinstance(data.get("risk"), dict) else data
    sizing = data.get("sizing") if isinstance(data.get("sizing"), dict) else {}
    reasons: list[str] = []
    version = risk.get("config_version", data.get("config_version", 1))
    try:
        version_i = int(version)
    except (TypeError, ValueError):
        version_i = 1
        reasons.append("malformed_config_version")
    hard = risk.get("hard_max_risk_pct")
    max_risk = risk.get("max_risk_pct", data.get("max_risk_pct"))
    sizing_risk = sizing.get("risk_pct") if isinstance(sizing, dict) else None
    if hard is not None and max_risk is not None:
        try:
            if float(max_risk) > float(hard) + 1e-12:
                reasons.append("max_risk_pct_exceeds_hard_max")
        except (TypeError, ValueError):
            reasons.append("malformed_hard_max_risk_pct")
    if hard is not None and sizing_risk is not None:
        try:
            if float(sizing_risk) > float(hard) + 1e-12:
                reasons.append("sizing_risk_pct_exceeds_hard_max")
        except (TypeError, ValueError):
            reasons.append("malformed_sizing_risk_pct")
    if bool(risk.get("reduce_to_fit")) and str(data.get("mode") or "").lower() == "live":
        reasons.append("reduce_to_fit_disallowed_in_live")
    if version_i < RISK_SETTINGS_SCHEMA_VERSION and reasons:
        reasons.append("legacy_config_requires_review")
    elif version_i < RISK_SETTINGS_SCHEMA_VERSION and hard is None and max_risk is not None:
        # Unversioned ceiling vs factory cap: keep the stricter value, review if loose.
        try:
            if float(max_risk) > 2.0 + 1e-12:
                reasons.append("legacy_max_risk_above_factory_ceiling")
        except (TypeError, ValueError):
            reasons.append("malformed_max_risk_pct")
    return reasons
