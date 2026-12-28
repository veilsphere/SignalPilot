"""Dashboard helpers for the Telegram settings page."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from signalpilot.config import AppConfig
from signalpilot.envfile import read_env_map
from signalpilot.gui.configio import secret_masks
from signalpilot.notify.telegram_meta import load_meta
from signalpilot.notify.telegram_poll import ENV_TELEGRAM_BOT_TOKEN
from signalpilot.notify.telegram_probe import probe_bot_token

_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
_BERLIN = ZoneInfo("Europe/Berlin")


@dataclass(frozen=True)
class TelegramPageState:
    connected: bool
    bot_username: str | None
    token_masked: str
    has_token: bool
    admin_chat_id: str
    enabled: bool
    telegram_on: bool
    reporting_on: bool
    digest_hour: int
    poll_seconds: float
    last_report_at: str | None


def validate_telegram_token(raw: str) -> bool:
    return bool(_TOKEN_RE.match((raw or "").strip()))


def validate_digest_hour(raw: str) -> int | None:
    try:
        value = int((raw or "").strip())
    except ValueError:
        return None
    if value < 0 or value > 23:
        return None
    return value


def validate_poll_seconds(raw: str) -> float | None:
    try:
        value = float((raw or "").strip())
    except ValueError:
        return None
    if value < 0.5 or value > 60.0:
        return None
    return value


def validate_chat_id(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text or not text.isdigit():
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    if value <= 0:
        return None
    return value


def format_last_report(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    return dt.astimezone(_BERLIN).strftime("%Y-%m-%d %H:%M %Z")


def build_telegram_page_state(
    *,
    cfg: AppConfig,
    env_path: Path,
    data_dir: Path,
    transport: httpx.BaseTransport | None = None,
) -> TelegramPageState:
    masks = secret_masks(env_path)
    values = read_env_map(env_path)
    token = (values.get(ENV_TELEGRAM_BOT_TOKEN) or "").strip()
    masked = masks.get(ENV_TELEGRAM_BOT_TOKEN, "")
    probe = probe_bot_token(token, transport=transport) if token else None
    meta = load_meta(data_dir)
    chat = ""
    if cfg.notifications.telegram_chat_ids:
        chat = str(cfg.notifications.telegram_chat_ids[0])
    return TelegramPageState(
        connected=bool(probe and probe.ok),
        bot_username=probe.username if probe else None,
        token_masked=masked,
        has_token=bool(token),
        admin_chat_id=chat,
        enabled=cfg.notifications.enabled,
        telegram_on=cfg.notifications.telegram,
        reporting_on=cfg.notifications.telegram_reporting,
        digest_hour=int(cfg.notifications.telegram_digest_hour),
        poll_seconds=float(cfg.notifications.telegram_poll_seconds),
        last_report_at=format_last_report(meta.last_report_at),
    )
