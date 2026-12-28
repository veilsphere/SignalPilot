"""Shared Telegram notifier + poll wiring for GUI and telegram-worker."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from signalpilot.gui.botctl import BotController
from signalpilot.gui.configio import load_app_config
from signalpilot.gui.live_arm import is_live_armed
from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.telegram_bridge import context_from_db
from signalpilot.notify.telegram_gui_control import GuiTelegramControl
from signalpilot.notify.telegram_lang import load_chat_languages, save_chat_language
from signalpilot.notify.telegram_meta import load_meta, save_meta
from signalpilot.notify.telegram_poll import TelegramPollService, telegram_token_from_env
from signalpilot.notify.telegram_reports import build_report_bundle
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)
_BERLIN = ZoneInfo("Europe/Berlin")


@dataclass
class TelegramRuntimeHandles:
    notifier: TelegramNotifier
    poll: TelegramPollService
    gui_ctl: GuiTelegramControl
    config_path: Path


def build_telegram_runtime(
    *,
    root: Path,
    config_path: Path,
    data_dir: Path,
    long_poll: bool = False,
) -> TelegramRuntimeHandles | None:
    cfg = load_app_config(config_path if config_path.is_file() else None)
    if not cfg.notifications.enabled or not cfg.notifications.telegram:
        return None
    chat_ids = cfg.notifications.telegram_chat_ids
    if not chat_ids:
        logger.info("telegram: no admin chat id configured")
        return None
    token = telegram_token_from_env()
    if not token:
        logger.info("telegram: no bot token in env (waiting for settings)")
        return None
    assert cfg.db_path is not None
    gui_ctl = GuiTelegramControl(
        cfg=cfg,
        data_dir=data_dir,
        config_path=config_path,
        root=root,
    )

    def _context() -> dict[str, Any]:
        conn = storage.connect(cfg.db_path)
        try:
            storage.init_schema(conn)
            bot = BotController(data_dir).status()
            state = "running" if bot.running else "stopped"
            ctx = context_from_db(conn, mode=cfg.mode.value, state=state)
            ctx["bot_running"] = bot.running
            ctx["live_armed"] = is_live_armed(data_dir)
            return ctx
        finally:
            conn.close()

    def _report_provider(lang: str) -> str:
        conn = storage.connect(cfg.db_path)
        try:
            bundle = build_report_bundle(
                conn,
                mode=cfg.mode.value,
                bot_running=gui_ctl.bot_running(),
                process_state="running" if gui_ctl.bot_running() else "stopped",
                for_digest=False,
                lang=lang,
            )
            return bundle.full_report_text
        finally:
            conn.close()

    def _digest_provider(lang: str) -> str:
        conn = storage.connect(cfg.db_path)
        try:
            bundle = build_report_bundle(
                conn,
                mode=cfg.mode.value,
                bot_running=gui_ctl.bot_running(),
                process_state="running" if gui_ctl.bot_running() else "stopped",
                for_digest=True,
                lang=lang,
            )
            return bundle.digest_text
        finally:
            conn.close()

    notifier = TelegramNotifier(
        token=token,
        allowed_chat_ids=chat_ids,
        context_provider=_context,
        execution_control=gui_ctl,
        chat_languages=load_chat_languages(data_dir),
        lang_persist=lambda cid, lang: save_chat_language(data_dir, cid, lang),
        report_provider=_report_provider,
        digest_provider=_digest_provider,
        status_extra=lambda: {"reporting_enabled": cfg.notifications.telegram_reporting},
        data_dir=data_dir,
        use_outbox=True,
    )
    notifier.start_outbox_sender()
    poll = TelegramPollService(
        token=token,
        notifier=notifier,
        interval_seconds=cfg.notifications.telegram_poll_seconds,
        long_poll=long_poll,
        timeout_seconds=35.0 if long_poll else 25.0,
    )
    return TelegramRuntimeHandles(
        notifier=notifier,
        poll=poll,
        gui_ctl=gui_ctl,
        config_path=config_path,
    )


def run_digest_loop(
    *,
    stop_event: Any,
    data_dir: Path,
    config_path: Path,
    notifier: TelegramNotifier,
    chat_ids: list[int],
) -> None:
    admin = chat_ids[0] if chat_ids else 0
    while not stop_event.is_set():
        cfg = load_app_config(config_path if config_path.is_file() else None)
        if not cfg.notifications.telegram_reporting:
            stop_event.wait(60.0)
            continue
        now = datetime.now(_BERLIN)
        target_hour = int(cfg.notifications.telegram_digest_hour)
        meta = load_meta(data_dir)
        today = now.strftime("%Y-%m-%d")
        if now.hour == target_hour and meta.last_digest_date != today:
            if admin:
                text = notifier.build_digest_text(admin)
                if notifier.send(text, chat_id=admin):
                    meta.last_digest_date = today
                    meta.last_report_at = now.astimezone(_BERLIN).isoformat()
                    save_meta(data_dir, meta)
        stop_event.wait(30.0)
