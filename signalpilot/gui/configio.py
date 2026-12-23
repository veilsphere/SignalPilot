"""Read/write local YAML config and masked secret views for the GUI."""

from __future__ import annotations

from pathlib import Path

import yaml

from signalpilot.config import AppConfig, load_config
from signalpilot.envfile import mask_secret, read_env_map, upsert_env_keys
from signalpilot.signals.symbol_denylist import parse_symbol_list

ENV_TELEGRAM_BOT_TOKEN = "SIGNALPILOT_TELEGRAM_BOT_TOKEN"

from signalpilot.secrets import (
    ENV_EXCHANGE_API_KEY,
    ENV_EXCHANGE_API_SECRET,
    ENV_EXCHANGE_PASSPHRASE,
    ENV_EXCHANGE_UID,
    ENV_MTB_API_KEY,
)


def default_config_path(root: Path | None = None) -> Path:
    base = root or Path.cwd()
    local = base / "configs" / "local.yaml"
    return local


def resolve_config_path(explicit: Path | None = None, root: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    candidate = default_config_path(root)
    if candidate.is_file():
        return candidate
    return candidate  # may not exist yet; callers create via save


def load_app_config(config_path: Path | None) -> AppConfig:
    # In-memory migrate/clamp only — never rewrite YAML from a page view.
    if config_path is not None and config_path.is_file():
        return load_config(config_path, persist_migration=False)
    return load_config(persist_migration=False)


def save_app_config(cfg: AppConfig, path: Path) -> None:
    """Write YAML without secrets. Uses model_dump with Path → str."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = cfg.model_dump(mode="json")
    # Keep process_state as stopped in file; runtime state is process-based.
    text = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
    path.write_text(text, encoding="utf-8")


def secret_masks(env_path: Path | None = None) -> dict[str, str]:
    values = read_env_map(env_path)
    keys = (
        ENV_MTB_API_KEY,
        ENV_EXCHANGE_API_KEY,
        ENV_EXCHANGE_API_SECRET,
        ENV_EXCHANGE_PASSPHRASE,
        ENV_EXCHANGE_UID,
        ENV_TELEGRAM_BOT_TOKEN,
    )
    return {k: mask_secret(values.get(k)) for k in keys}


def save_secrets_from_form(
    *,
    mtb_key: str | None,
    exchange_key: str | None,
    exchange_secret: str | None,
    passphrase: str | None,
    uid: str | None,
    env_path: Path | None = None,
) -> Path:
    """Upsert secrets. Blank fields keep previous values (never clear by accident)."""
    return upsert_env_keys(
        {
            ENV_MTB_API_KEY: mtb_key,
            ENV_EXCHANGE_API_KEY: exchange_key,
            ENV_EXCHANGE_API_SECRET: exchange_secret,
            ENV_EXCHANGE_PASSPHRASE: passphrase,
            ENV_EXCHANGE_UID: uid,
        },
        env_path,
        skip_empty=True,
    )


def save_telegram_token_from_form(
    *,
    bot_token: str | None,
    env_path: Path | None = None,
) -> Path:
    return upsert_env_keys({ENV_TELEGRAM_BOT_TOKEN: bot_token}, env_path, skip_empty=True)


def merge_telegram_notifications(
    cfg: AppConfig,
    *,
    enabled: bool,
    telegram: bool,
    telegram_reporting: bool,
    telegram_chat_id: int | None,
    telegram_digest_hour: int,
    telegram_poll_seconds: float,
) -> AppConfig:
    data = cfg.model_dump(mode="json")
    chat_ids = [int(telegram_chat_id)] if telegram_chat_id is not None else []
    data["notifications"] = {
        **data.get("notifications", {}),
        "enabled": enabled,
        "telegram": telegram,
        "telegram_reporting": telegram_reporting,
        "telegram_chat_ids": chat_ids,
        "telegram_digest_hour": int(telegram_digest_hour),
        "telegram_poll_seconds": float(telegram_poll_seconds),
    }
    return AppConfig.model_validate(data)


def trading_keys_ready(env_path: Path | None, cfg: AppConfig) -> bool:
    values = read_env_map(env_path)
    if not (values.get(ENV_MTB_API_KEY) or "").strip():
        return False
    if not (values.get(ENV_EXCHANGE_API_KEY) or "").strip():
        return False
    if not (values.get(ENV_EXCHANGE_API_SECRET) or "").strip():
        return False
    if cfg.exchange.name == "kucoin" and not (values.get(ENV_EXCHANGE_PASSPHRASE) or "").strip():
        return False
    return True


def is_simple_setup_complete(cfg: AppConfig, env_path: Path | None) -> bool:
    if cfg.ui.setup_complete:
        return True
    return bool(cfg.ui.preset and trading_keys_ready(env_path, cfg))


def mark_setup_complete(cfg: AppConfig) -> AppConfig:
    data = cfg.model_dump(mode="json")
    data.setdefault("ui", {})
    data["ui"]["setup_complete"] = True
    return AppConfig.model_validate(data)


def parse_csv_list(raw: str) -> list[str]:
    parts = [p.strip() for p in raw.replace("\n", ",").split(",")]
    return [p for p in parts if p]


def list_to_csv(items: list[str]) -> str:
    return ", ".join(items)


def merge_setup_into_config(
    cfg: AppConfig,
    *,
    exchange: str,
    market_type: str,
) -> AppConfig:
    data = cfg.model_dump(mode="json")
    data["exchange"] = {
        **data.get("exchange", {}),
        "name": exchange,
        "market_type": market_type,
    }
    return AppConfig.model_validate(data)


def merge_mode_into_config(
    cfg: AppConfig,
    *,
    mode: str,
    no_withdrawal: bool,
) -> AppConfig:
    data = cfg.model_dump(mode="json")
    data["mode"] = mode
    data["exchange"] = {
        **data.get("exchange", {}),
        "i_confirm_no_withdrawal_permission": no_withdrawal,
    }
    return AppConfig.model_validate(data)


def risk_settings_are_risky(
    current: AppConfig,
    *,
    leverage: int,
    margin_mode: str,
    risk_pct: float,
    max_portfolio_risk_pct: float,
    daily_loss_limit_pct: float,
    weekly_loss_limit_pct: float,
    max_drawdown_pct: float,
) -> bool:
    """True when the operator should confirm they understand higher liquidation / loss caps."""
    if leverage > current.leverage or leverage >= 5:
        return True
    if margin_mode == "cross" and current.margin_mode == "isolated":
        return True
    if risk_pct > 1.0 or risk_pct > current.sizing.risk_pct:
        return True
    if max_portfolio_risk_pct > current.risk.max_portfolio_risk_pct:
        return True
    if daily_loss_limit_pct > current.risk.daily_loss_limit_pct:
        return True
    if weekly_loss_limit_pct > current.risk.weekly_loss_limit_pct:
        return True
    if max_drawdown_pct > current.risk.max_drawdown_pct:
        return True
    return False


def preview_risk_form(cfg: AppConfig, **fields: object) -> dict[str, object]:
    """Return requested vs effective risk without writing YAML."""
    from signalpilot.gui.risk_ux import risk_editor_state, validate_risk_payload

    err = validate_risk_payload(fields)
    state = risk_editor_state(cfg)
    state["error"] = err
    state["requested_preview"] = dict(fields)
    return state


def apply_risk_form(
    cfg: AppConfig,
    *,
    leverage: int,
    margin_mode: str,
    risk_pct: float,
    max_concurrent_positions: int,
    max_positions_per_symbol: int,
    max_portfolio_risk_pct: float,
    daily_loss_limit_pct: float,
    weekly_loss_limit_pct: float,
    max_drawdown_pct: float,
    flatten_on_kill: bool,
    on_daily_limit: str,
) -> AppConfig:
    data = cfg.model_dump(mode="json")
    data["leverage"] = leverage
    data["margin_mode"] = margin_mode
    data["sizing"] = {
        **data.get("sizing", {}),
        "mode": "risk_pct",
        "risk_pct": risk_pct,
    }
    data["risk"] = {
        **data.get("risk", {}),
        "max_concurrent_positions": max_concurrent_positions,
        "max_positions_per_symbol": max_positions_per_symbol,
        "max_portfolio_risk_pct": max_portfolio_risk_pct,
        "daily_loss_limit_pct": daily_loss_limit_pct,
        "weekly_loss_limit_pct": weekly_loss_limit_pct,
        "max_drawdown_pct": max_drawdown_pct,
        "flatten_on_kill": flatten_on_kill,
        "on_daily_limit": on_daily_limit,
    }
    return AppConfig.model_validate(data)


def apply_filters_form(
    cfg: AppConfig,
    *,
    strategy_ids: list[str],
    symbol_allow: list[str],
    symbol_deny: list[str],
    side_allow: list[str],
    follow_api: bool | None = None,
) -> AppConfig:
    sides = [s for s in side_allow if s in ("long", "short")]
    data = cfg.model_dump(mode="json")
    signals = {
        **data.get("signals", {}),
        "strategy_ids": strategy_ids,
        "symbol_allow": symbol_allow,
        "symbol_deny": parse_symbol_list(symbol_deny),
        "side_allow": sides or ["long", "short"],
    }
    if follow_api is not None:
        signals["follow_api"] = bool(follow_api)
    data["signals"] = signals
    return AppConfig.model_validate(data)


def apply_symbol_deny_list(cfg: AppConfig, symbol_deny: list[str]) -> AppConfig:
    """Replace the operator symbol denylist only; leave other filters untouched."""
    data = cfg.model_dump(mode="json")
    data["signals"] = {
        **data.get("signals", {}),
        "symbol_deny": parse_symbol_list(symbol_deny),
    }
    return AppConfig.model_validate(data)
