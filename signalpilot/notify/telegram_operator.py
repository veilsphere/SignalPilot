"""In-process Telegram poll + digest for the GUI (optional poll owner)."""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from signalpilot.gui.configio import load_app_config
from signalpilot.notify.telegram_poll import (
    ENV_TELEGRAM_POLL_OWNER,
    telegram_poll_owned_by_worker,
)
from signalpilot.notify.telegram_runtime import build_telegram_runtime, run_digest_loop
from signalpilot.notify.telegram_signal import signal_telegram_worker_reload

logger = logging.getLogger(__name__)

_BERLIN = ZoneInfo("Europe/Berlin")


class TelegramOperatorService:
    """Background poll + digest when GUI owns poll; sender-only when worker owns."""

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
        self._poll_service = None
        self._notifier = None
        self._lock = threading.Lock()

    def reload(self) -> None:
        owner = (os.environ.get(ENV_TELEGRAM_POLL_OWNER) or "").strip().lower()
        if owner in ("worker", "telegram") or telegram_poll_owned_by_worker():
            signal_telegram_worker_reload(self._data_dir)
            with self._lock:
                self._init_sender_only()
            return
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
        self._stop_notifier_outbox()
        self._poll_service = None
        self._notifier = None
        self._poll_thread = None
        self._digest_thread = None
        self._stop = threading.Event()

    def _stop_notifier_outbox(self) -> None:
        outbox = getattr(self._notifier, "_outbox", None)
        if outbox is not None:
            try:
                outbox.stop_sender()
            except Exception:  # noqa: BLE001
                pass

    def _init_sender_only(self) -> None:
        self._stop_notifier_outbox()
        handles = build_telegram_runtime(
            root=self._root,
            config_path=self._config_path,
            data_dir=self._data_dir,
            long_poll=False,
        )
        if handles is None:
            self._notifier = None
            return
        self._notifier = handles.notifier
        try:
            handles.poll.close()
        except Exception:  # noqa: BLE001
            pass

    def _start_unlocked(self) -> None:
        owner = (os.environ.get(ENV_TELEGRAM_POLL_OWNER) or "").strip().lower()
        if owner in ("worker", "telegram"):
            logger.info("telegram: poll owned by worker (GUI sender-only)")
            self._init_sender_only()
            return

        if not owner:
            os.environ[ENV_TELEGRAM_POLL_OWNER] = "gui"

        handles = build_telegram_runtime(
            root=self._root,
            config_path=self._config_path,
            data_dir=self._data_dir,
            long_poll=False,
        )
        if handles is None:
            return

        self._notifier = handles.notifier
        self._poll_service = handles.poll
        self._poll_thread = handles.poll.start_background(
            self._stop,
            interval_seconds=load_app_config(
                self._config_path if self._config_path.is_file() else None
            ).notifications.telegram_poll_seconds,
        )
        cfg = load_app_config(self._config_path if self._config_path.is_file() else None)
        if cfg.notifications.telegram_reporting and cfg.notifications.telegram_chat_ids:
            self._digest_thread = threading.Thread(
                target=run_digest_loop,
                kwargs={
                    "stop_event": self._stop,
                    "data_dir": self._data_dir,
                    "config_path": self._config_path,
                    "notifier": handles.notifier,
                    "chat_ids": cfg.notifications.telegram_chat_ids,
                },
                name="telegram-digest",
                daemon=True,
            )
            self._digest_thread.start()
        logger.info("telegram operator started (GUI poll owner)")

    def send_test_report(self) -> bool:
        with self._lock:
            if not self._notifier:
                self._init_sender_only()
            if not self._notifier:
                return False
            cfg = load_app_config(self._config_path if self._config_path.is_file() else None)
            ids = cfg.notifications.telegram_chat_ids
            if not ids:
                return False
            admin = ids[0]
            text = self._notifier.build_report_text(admin)
            # Verify real delivery against the Telegram API instead of only enqueueing.
            if not self._notifier.is_allowed(admin):
                return False
            result = self._notifier._deliver_send_message(  # noqa: SLF001
                chat_id=admin,
                text=text,
                parse_mode="HTML",
            )
            ok = bool(result.get("ok"))
            if not ok:
                logger.warning(
                    "telegram test send failed: status=%s error=%s",
                    result.get("status_code"),
                    str(result.get("error") or "")[:200],
                )
            if ok:
                from signalpilot.notify.telegram_meta import load_meta, save_meta

                meta = load_meta(self._data_dir)
                meta.last_report_at = datetime.now(_BERLIN).isoformat()
                save_meta(self._data_dir, meta)
            return ok
