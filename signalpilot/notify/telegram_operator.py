"""In-process Telegram poll + digest for the GUI (single getUpdates owner)."""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from signalpilot.gui.botctl import BotController
from signalpilot.gui.configio import load_app_config
from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.telegram_bridge import context_from_db
from signalpilot.notify.telegram_gui_control import GuiTelegramControl
from signalpilot.notify.telegram_lang import load_chat_languages, save_chat_language
from signalpilot.notify.telegram_meta import load_meta, save_meta
from signalpilot.notify.telegram_poll import (
    ENV_TELEGRAM_POLL_OWNER,
    TelegramPollService,
    telegram_token_from_env,
)
from signalpilot.notify.telegram_reports import build_report_bundle
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

_BERLIN = ZoneInfo("Europe/Berlin")


class TelegramOperatorService:
    """Background poll + digest; reloadable when settings change."""

    def __init__(
        self,
        *,
        root: Path,
        config_path: Path,
        data_dir: Path,
    ) -> None:
        self._root = Path(root)
        self._config_path = Path(config_path)
        self._data_dir = Path(data_dir)
        self._stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._digest_thread: threading.Thread | None = None
        self._poll_service: TelegramPollService | None = None
        self._notifier: TelegramNotifier | None = None
        self._lock = threading.Lock()

    def reload(self) -> None:
        with self._lock:
            self._shutdown_unlocked()
            self._start_unlocked()

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown_unlocked()

    def _shutdown_unlocked(self) -> None:
        self._stop.set()
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=5.0)
        if self._digest_thread and self._digest_thread.is_alive():
            self._digest_thread.join(timeout=5.0)
        if self._poll_service:
            try:
                self._poll_service.close()
            except Exception:  # noqa: BLE001
                pass
        self._poll_service = None
        self._notifier = None
        self._poll_thread = None
        self._digest_thread = None
        self._stop = threading.Event()

    def _start_unlocked(self) -> None:
        os.environ[ENV_TELEGRAM_POLL_OWNER] = "gui"
        cfg = load_app_config(self._config_path if self._config_path.is_file() else None)
        if not cfg.notifications.enabled or not cfg.notifications.telegram:
            return
        chat_ids = cfg.notifications.telegram_chat_ids
        if not chat_ids:
            logger.info("telegram: no admin chat id configured")
            return
        token = telegram_token_from_env()
        if not token:
            logger.info("telegram: no bot token in env")
            return
        assert cfg.db_path is not None
        gui_ctl = GuiTelegramControl(
            cfg=cfg,
            data_dir=self._data_dir,
            config_path=self._config_path,
            root=self._root,
        )

        def _context() -> dict[str, Any]:
            conn = storage.connect(cfg.db_path)
            try:
                storage.init_schema(conn)
                bot = BotController(self._data_dir).status()
                state = "running" if bot.running else "stopped"
                ctx = context_from_db(conn, mode=cfg.mode.value, state=state)
                ctx["bot_running"] = bot.running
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
            chat_languages=load_chat_languages(self._data_dir),
            lang_persist=lambda cid, lang: save_chat_language(self._data_dir, cid, lang),
            report_provider=_report_provider,
            digest_provider=_digest_provider,
            status_extra=lambda: {"reporting_enabled": cfg.notifications.telegram_reporting},
        )
        poll = TelegramPollService(
            token=token,
            notifier=notifier,
            interval_seconds=cfg.notifications.telegram_poll_seconds,
        )
        self._notifier = notifier
        self._poll_service = poll
        self._poll_thread = poll.start_background(self._stop)
        if cfg.notifications.telegram_reporting:
            self._digest_thread = threading.Thread(
                target=self._digest_loop,
                args=(cfg, chat_ids),
                name="telegram-digest",
                daemon=True,
            )
            self._digest_thread.start()
        logger.info("telegram operator started (GUI poll owner)")

    def _digest_loop(self, cfg: Any, chat_ids: list[int]) -> None:
        admin = chat_ids[0] if chat_ids else 0
        while not self._stop.is_set():
            cfg = load_app_config(self._config_path if self._config_path.is_file() else None)
            if not cfg.notifications.telegram_reporting:
                self._stop.wait(60.0)
                continue
            now = datetime.now(_BERLIN)
            target_hour = int(cfg.notifications.telegram_digest_hour)
            meta = load_meta(self._data_dir)
            today = now.strftime("%Y-%m-%d")
            if now.hour == target_hour and meta.last_digest_date != today:
                if self._notifier and admin:
                    text = self._notifier.build_digest_text(admin)
                    if self._notifier.send(text, chat_id=admin):
                        meta.last_digest_date = today
                        meta.last_report_at = now.astimezone(_BERLIN).isoformat()
                        save_meta(self._data_dir, meta)
            self._stop.wait(30.0)

    def send_test_report(self) -> bool:
        with self._lock:
            if not self._notifier:
                return False
            cfg = load_app_config(self._config_path if self._config_path.is_file() else None)
            ids = cfg.notifications.telegram_chat_ids
            if not ids:
                return False
            admin = ids[0]
            text = self._notifier.build_report_text(admin)
            ok = self._notifier.send(text, chat_id=admin)
            if ok:
                meta = load_meta(self._data_dir)
                meta.last_report_at = datetime.now(_BERLIN).isoformat()
                save_meta(self._data_dir, meta)
            return ok