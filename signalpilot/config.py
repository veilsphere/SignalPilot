"""Load and validate YAML config (pydantic v2, extra=forbid)."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Keys that must never appear in committed/example YAML as secret values.
_SECRET_FIELD_HINTS = (
    "api_key",
    "api_secret",
    "secret",
    "passphrase",
    "password",
    "token",
    "private_key",
    "mtb_api_key",
    "exchange_api_key",
    "exchange_api_secret",
    "signing_secret",
)


class Mode(StrEnum):
    paper = "paper"
    testnet = "testnet"
    live = "live"
    backtest = "backtest"
    shadow = "shadow"


class ProcessState(StrEnum):
    stopped = "stopped"
    running = "running"
    paused = "paused"
    killed = "killed"


class SizingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["fixed_usdt", "pct_equity", "risk_pct", "kelly_capped"] = "risk_pct"
    risk_pct: float = Field(default=1.0, ge=0.0, le=100.0)
    kelly_cap: float = Field(default=0.25, ge=0.0, le=1.0)
    fixed_usdt: float | None = Field(default=None, gt=0.0)
    pct_equity: float | None = Field(default=None, gt=0.0, le=100.0)
    max_notional_usdt: float | None = Field(default=None, gt=0.0)


class EntryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["limit", "market"] = "limit"
    max_slippage_pct: float = Field(default=0.15, ge=0.0)
    # Adverse-side R fraction (MTB may publish up to ~0.25R from entry). Cap is
    # max(max_slippage_pct, max_adverse_r * stop_distance_pct), never above 0.25R.
    max_adverse_r: float = Field(default=0.10, ge=0.0, le=0.25)
    staleness_seconds: int = Field(default=300, ge=0)
    # Fallback cancel for resting entries with no fill when the signal has no
    # ``entry_expires_at`` / ``expires_at``. Ignored when the signal deadline is
    # set (Studio 4/6/12h). 0 = off for the fallback only.
    unfilled_timeout_seconds: int = Field(default=1800, ge=0)
    use_all_entry_levels: bool = False
    # MYT-40: cancel+replace resting limits when mark trades through favorably.
    requote_traded_through_enabled: bool = False
    requote_traded_through_min_interval_seconds: int = Field(default=600, ge=60)


class TpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    split: Literal["even", "first_heavy", "custom"] = "even"
    custom_portions: list[float] | None = None


class TrailingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    after_tp: int = Field(default=1, ge=0)
    trail_pct: float = Field(default=0.5, ge=0.0)


class SlConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    move_to_breakeven_after_tp: int = Field(default=1, ge=0)
    be_offset_pct: float = Field(default=0.0, ge=0.0)
    # MYT-40: tighten stop to entry when unrealized profit reaches this fraction of R.
    auto_be_protect_enabled: bool = False
    auto_be_protect_at_r: float = Field(default=0.5, ge=0.0)
    trailing: TrailingConfig = Field(default_factory=TrailingConfig)


class DcaConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class RiskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_concurrent_positions: int = Field(default=5, ge=1)
    max_positions_per_symbol: int = Field(default=1, ge=1)
    max_positions_per_strategy: int = Field(default=2, ge=1)
    max_entries_per_hour: int = Field(default=2, ge=1)
    max_correlated_alts: int = Field(default=2, ge=1)
    max_total_notional_usdt: float | None = Field(default=None, gt=0.0)
    max_portfolio_risk_pct: float = Field(default=2.0, ge=0.0, le=100.0)
    daily_loss_limit_pct: float = Field(default=3.0, ge=0.0)
    weekly_loss_limit_pct: float = Field(default=5.0, ge=0.0)
    max_drawdown_pct: float = Field(default=10.0, ge=0.0)
    # Hard cap on |entry-stop|/entry for spot (and non-swap signals); mirrored on
    # safety.stop_distance_max_pct. USDT-M futures use max_stop_distance_pct_usdt_swap
    # (wider stops OK: risk_pct sizing shrinks qty so $ risk stays capped).
    max_stop_distance_pct: float = Field(default=6.0, gt=0.0, le=100.0)
    max_stop_distance_pct_usdt_swap: float = Field(default=15.0, gt=0.0, le=100.0)
    on_daily_limit: Literal["stop_new", "flatten"] = "stop_new"
    flatten_on_kill: bool = False
    cooldown_seconds_after_sl: int = Field(default=0, ge=0)
    losing_streak_limit: int = Field(default=3, ge=1)
    losing_streak_pause_hours: float = Field(default=12.0, gt=0.0, le=168.0)
    # When true, YAML may exceed factory safe caps (logged WARNING every start).
    allow_unsafe_override: bool = False
    config_version: int = Field(default=1, ge=1)
    # User hard ceiling per trade; never exceeded even when follow_api is off
    # and the API requests a higher value. None → use env max / sizing.risk_pct.
    hard_max_risk_pct: float | None = Field(default=None, gt=0.0, le=100.0)
    # Paper-only opt-in to shrink qty to remaining portfolio budget. Independent
    # of follow_api. Disallowed in live mode.
    reduce_to_fit: bool = False
    # Legacy conflict: block new entries, keep exits / reconcile.
    requires_review: bool = False


def _default_sides() -> list[Literal["long", "short"]]:
    return ["long", "short"]


class SignalsFilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_allow: list[str] = Field(default_factory=list)
    # Fail-closed default: MTB #154 (k5) is denied after the 2026-12-04 wipeout.
    strategy_deny: list[str] = Field(default_factory=lambda: ["154"])
    # Empty = accept all strategy ids (minus deny). Values compared as strings.
    # When non-empty, ONLY listed ids execute (allowlist). Binding under follow_api.
    strategy_ids: list[str] = Field(default_factory=list)
    symbol_allow: list[str] = Field(default_factory=list)
    symbol_deny: list[str] = Field(default_factory=list)
    side_allow: list[Literal["long", "short"]] = Field(default_factory=_default_sides)
    min_score: float | None = None
    min_site_win_rate: float | None = None
    min_site_trades: int | None = None
    min_site_profit_factor: float | None = None
    require_sl: bool = True
    require_at_least_one_tp: bool = True
    # Refuse to trade when side could not be resolved (and was not safely inferred).
    require_known_side: bool = True
    drop_paper_or_inactive: bool = True
    # Opt-in: MTB API is the source of truth for active/live signals.
    # When true, soft local entry filters are bypassed (regime, reconcile
    # hold, hard signal-age skips, automatic entry pauses). Strategy
    # allow/deny/ids, portfolio guards, stop-distance caps, drawdown/loss
    # kills, and free-margin checks still bind — follow_api never bypasses
    # them. A hard too_old skip is replaced by a near-entry rule (zone, else
    # slippage). Paper or inactive API labels are still respected. Operator
    # kill and operator-initiated emergency still apply. Default remains off.
    follow_api: bool = False
    max_age_seconds: int = Field(default=300, ge=0)
    infer_close_when_missing: bool = True
    poll_interval_seconds: int = Field(default=15, ge=5)
    # Site docs / OpenAPI: ~60 requests per minute per API key (429 + Retry-After).
    rate_limit_per_minute: int = Field(default=60, ge=1, le=60)


class ExchangeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    use_native_kucoin: bool = True
    name: Literal[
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
    ] = "binance"
    market_type: Literal["usdt_swap", "spot"] = "spot"
    i_confirm_no_withdrawal_permission: bool = False


class ExecutionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    unprotected_timeout_seconds: int = Field(default=10, ge=1)
    allow_unprotected_spot_exits: bool = False
    # Late-fill / TP / SL watcher. Kept deliberately slow to protect the venue
    # rate limit: <= fill_check_max_lookups order lookups every N seconds.
    fill_check_interval_seconds: int = Field(default=30, ge=10)
    fill_check_max_lookups: int = Field(default=3, ge=1, le=10)


class ExitsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Mirror MyTraderBot closes on the exchange (cancel entries, reduce-only
    # flatten, then cancel SL/TP). Only explicit API statuses count; a signal
    # missing from the open list is re-checked, never closed blindly.
    honor_site_close: bool = True
    # The closed status must be seen on this many separate polls before acting.
    close_confirm_polls: int = Field(default=2, ge=1, le=5)
    # Record + notify only; send no orders (for testing the mirror safely).
    close_dry_run: bool = False


class RecoveryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adopt_orphans: bool = False
    fallback_sl_pct: float | None = None
    block_entries_until_reconciled: bool = True


class ReconcilerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    interval_seconds: int = Field(default=300, ge=60)
    reentry: bool = True
    # Held open/pending signals not seen in the update stream for this long are
    # re-checked via GET /ext/signals/{id} (never inferred closed).
    stale_signal_seconds: int = Field(default=600, ge=60, le=86400)
    # Consecutive GET-by-id HTTP 404s (over >= 15 min) before one unreachable alert.
    persistent_404_alert_checks: int = Field(default=3, ge=1, le=50)
    # Paper-only opt-in to reconsider a sticky risk/sizing skip after a material
    # state change. Default OFF. Live / testnet ignore this and keep skips sticky.
    reconsider_risk_skips: bool = False
    reconsider_risk_skips_max_attempts: int = Field(default=3, ge=1, le=5)


class SafetyConfig(BaseModel):
    """Runtime protections (safe defaults ON). Never open/close positions by themselves."""

    model_config = ConfigDict(extra="forbid")

    venue_stop_audit: bool = True
    # Skip venue-stop repair only while an open entry is younger than this.
    # After the grace, a resting/partial entry must not block SL repair on a live position.
    entry_grace_seconds: float = Field(default=90.0, ge=0.0, le=3600.0)
    circuit_breaker: bool = True
    circuit_breaker_max_failures: int = Field(default=5, ge=1, le=100)
    circuit_breaker_window_seconds: int = Field(default=600, ge=60)
    circuit_breaker_cooldown_seconds: int = Field(default=1800, ge=60)
    pre_trade_guard: bool = True
    max_entry_deviation_pct: float = Field(default=1.0, gt=0.0, le=100.0)
    max_total_notional_x_equity: float = Field(default=3.0, gt=0.0)
    stop_distance_min_pct: float = Field(default=0.05, gt=0.0, le=100.0)
    stop_distance_max_pct: float = Field(default=6.0, gt=0.0, le=100.0)
    # Pre-trade + portfolio guard cap for usdt_swap (exchange or signal market_type).
    stop_distance_max_pct_usdt_swap: float = Field(default=15.0, gt=0.0, le=100.0)
    validate_at_startup: bool = True


class EmergencyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    l3_reduce_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    auto_apply_l2: bool = True
    auto_apply_l3: bool = False


class NotificationsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    telegram: bool = False
    telegram_poll_seconds: float = Field(default=2.0, ge=0.5, le=60.0)
    telegram_chat_ids: list[int] = Field(default_factory=list)
    telegram_reporting: bool = False
    trade_alerts: bool = True
    telegram_digest_hour: int = Field(default=8, ge=0, le=23)


class PaperConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    starting_balance_usdt: float = Field(default=10_000.0, gt=0.0)


class UiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view: Literal["simple", "pro"] = "simple"
    preset: str | None = None
    setup_complete: bool = False


class AppConfig(BaseModel):
    """Root config. Unknown keys fail fast."""

    model_config = ConfigDict(extra="forbid")

    mode: Mode = Mode.paper
    process_state: ProcessState = ProcessState.stopped
    leverage: int = Field(default=1, ge=1)
    margin_mode: Literal["isolated", "cross"] = "isolated"
    time_stop_hours: float = Field(default=0.0, ge=0.0)
    data_dir: Path = Field(default=Path("data"))
    db_path: Path | None = None
    mtb_base_url: str = "https://mytraderbot.online/api/v1"

    sizing: SizingConfig = Field(default_factory=SizingConfig)
    entry: EntryConfig = Field(default_factory=EntryConfig)
    tp: TpConfig = Field(default_factory=TpConfig)
    sl: SlConfig = Field(default_factory=SlConfig)
    dca: DcaConfig = Field(default_factory=DcaConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    signals: SignalsFilterConfig = Field(default_factory=SignalsFilterConfig)
    exchange: ExchangeConfig = Field(default_factory=ExchangeConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    exits: ExitsConfig = Field(default_factory=ExitsConfig)
    recovery: RecoveryConfig = Field(default_factory=RecoveryConfig)
    reconciler: ReconcilerConfig = Field(default_factory=ReconcilerConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    emergency: EmergencyConfig = Field(default_factory=EmergencyConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    paper: PaperConfig = Field(default_factory=PaperConfig)
    ui: UiConfig = Field(default_factory=UiConfig)

    @field_validator("data_dir", mode="before")
    @classmethod
    def _pathify(cls, value: Any) -> Path:
        return Path(value) if not isinstance(value, Path) else value

    @model_validator(mode="after")
    def _resolve_db_path(self) -> AppConfig:
        if self.db_path is None:
            object.__setattr__(self, "db_path", self.data_dir / "signalpilot.db")
        else:
            object.__setattr__(self, "db_path", Path(self.db_path))
        return self


class ConfigError(ValueError):
    """Invalid configuration."""


def _walk_secret_keys(obj: Any, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_l = str(key).lower()
            child = f"{path}.{key}" if path else str(key)
            if any(hint in key_l for hint in _SECRET_FIELD_HINTS):
                if value not in (None, "", False, True) and not (
                    isinstance(value, str) and value.startswith("${")
                ):
                    # Allow placeholder comments / empty; reject real-looking values.
                    if isinstance(value, str) and value.strip():
                        found.append(child)
                    elif not isinstance(value, str):
                        found.append(child)
            found.extend(_walk_secret_keys(value, child))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            found.extend(_walk_secret_keys(item, f"{path}[{i}]"))
    return found


def load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ConfigError("Config root must be a mapping")
    return data


def refuse_inline_secrets(raw: dict[str, Any]) -> None:
    hits = _walk_secret_keys(raw)
    if hits:
        joined = ", ".join(hits)
        raise ConfigError(
            f"Refusing to start: secret-looking field(s) in YAML ({joined}). "
            "Put secrets in environment variables (SIGNALPILOT_*) or the OS keyring, "
            "never in committed config."
        )


def load_config(
    path: Path | None = None,
    *,
    overrides: dict[str, Any] | None = None,
    migrate: bool = True,
    persist_migration: bool | None = None,
) -> AppConfig:
    """Load config from YAML (optional) plus overrides. Defaults are safest paper settings.

    When ``migrate`` is true (default), missing risk keys are filled and — for
    plain on-disk loads — values looser than factory safe caps are clamped
    (unless ``risk.allow_unsafe_override``). Set ``persist_migration=True`` to
    backup+rewrite the YAML (trader start / update script). GUI reads should
    pass ``persist_migration=False`` so viewing a page does not rewrite files.
    """
    raw: dict[str, Any] = {}
    if path is not None:
        raw = load_yaml_dict(path)
        refuse_inline_secrets(raw)
    if overrides:
        # Shallow-merge top-level; nested override dicts replace whole sections.
        raw = {**raw, **overrides}
    if migrate:
        from signalpilot.risk.safe_defaults import apply_safe_risk_defaults

        # On-disk startup: fill missing + clamp loose values.
        # Programmatic overrides (tests/tools): fill missing only — do not clamp
        # intentional fixture caps.
        on_disk = path is not None and overrides is None
        if persist_migration is None:
            persist_migration = False
        raw, _changes = apply_safe_risk_defaults(
            raw,
            path=path if (on_disk and persist_migration) else None,
            write=bool(on_disk and persist_migration),
            clamp_loose=on_disk or (path is None and not overrides),
        )
    try:
        cfg = AppConfig.model_validate(raw)
    except Exception as exc:  # pydantic ValidationError
        raise ConfigError(str(exc)) from exc
    from signalpilot.risk.settings import detect_legacy_risk_conflict

    conflicts = detect_legacy_risk_conflict(raw if isinstance(raw, dict) else {})
    if conflicts and not cfg.risk.requires_review:
        risk = cfg.risk.model_copy(update={"requires_review": True})
        cfg = cfg.model_copy(update={"risk": risk})
    if cfg.mode == Mode.live and cfg.risk.reduce_to_fit:
        risk = cfg.risk.model_copy(update={"reduce_to_fit": False, "requires_review": True})
        cfg = cfg.model_copy(update={"risk": risk})
    if cfg.reconciler.reconsider_risk_skips and cfg.mode != Mode.paper:
        rec = cfg.reconciler.model_copy(update={"reconsider_risk_skips": False})
        cfg = cfg.model_copy(update={"reconciler": rec})
    from signalpilot.config_consistency import validate_config_or_raise

    validate_config_or_raise(cfg)
    return cfg


def default_config() -> AppConfig:
    return AppConfig()
