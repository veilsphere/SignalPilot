"""Dedicated telegram-worker process (sole getUpdates owner)."""

from __future__ import annotations

import logging
import os
import signal
import threading
from pathlib import Path

from signalpilot.envfile import load_env_file
from signalpilot.gui.botctl import ENV_TRADER_UNIT
from signalpilot.notify.telegram_poll import ENV_TELEGRAM_POLL_OWNER
from signalpilot.notify.telegram_runtime import build_telegram_runtime, run_digest_loop
from signalpilot.notify.telegram_signal import telegram_worker_pid_path

logger = logging.getLogger(__name__)


def run_telegram_worker(
    *,
    root: Path,
    config_path: Path,
    data_dir: Path,
    env_path: Path | None = None,
) -> None:
    os.environ[ENV_TELEGRAM_POLL_OWNER] = "worker"
    if env_path and env_path.is_file():
        load_env_file(env_path)
    os.environ.setdefault(ENV_TRADER_UNIT, "signalpilot-trader.service")

    stop = threading.Event()
    reload = threading.Event()

    def _on_hup(_signum: int, _frame: object | None) -> None:
        logger.info("telegram-worker: SIGHUP reload")
        reload.set()

    def _on_term(_signum: int, _frame: object | None) -> None:
        stop.set()

    signal.signal(signal.SIGHUP, _on_hup)
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    pid_path = telegram_worker_pid_path(data_dir)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    poll_thread: threading.Thread | None = None
    digest_thread: threading.Thread | None = None
    stale_thread: threading.Thread | None = None
    handles = None
    env_loaded_once = False

    try:
        while not stop.is_set():
            if handles is not None:
                old_outbox = getattr(handles.notifier, "_outbox", None)
                if old_outbox is not None:
                    try:
                        old_outbox.stop_sender()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    handles.poll.close()
                except Exception:  # noqa: BLE001
                    pass
                handles = None
                poll_thread = None
                digest_thread = None
                stale_thread = None

            if env_path and env_path.is_file():
                # Reload after SIGHUP/retry: pick up a token newly saved from the GUI.
                load_env_file(env_path, override=env_loaded_once)
            env_loaded_once = True
            os.environ.setdefault(ENV_TRADER_UNIT, "signalpilot-trader.service")

            handles = build_telegram_runtime(
                root=root,
                config_path=config_path,
                data_dir=data_dir,
                long_poll=True,
            )
            reload.clear()

            if handles is None:
                logger.warning(
                    "telegram-worker: not ready (token, chat id, or notifications disabled); retrying"  # noqa: E501
                )
                stop.wait(15.0)
                continue

            handles.notifier.start_outbox_sender()
            poll_thread = handles.poll.start_background(stop, interval_seconds=0.5)
            from signalpilot.gui.configio import load_app_config

            cfg = load_app_config(config_path if config_path.is_file() else None)
            ids = cfg.notifications.telegram_chat_ids
            if cfg.notifications.telegram_reporting and ids:
                digest_thread = threading.Thread(
                    target=run_digest_loop,
                    kwargs={
                        "stop_event": stop,
                        "data_dir": data_dir,
                        "config_path": config_path,
                        "notifier": handles.notifier,
                        "chat_ids": ids,
                    },
                    name="telegram-digest",
                    daemon=True,
                )
                digest_thread.start()

            from signalpilot.notify.trader_stale_watch import TraderStaleWatcher

            stale_stop = threading.Event()  # per-generation: a reload stops the old watcher

            def _stale_notify(text: str, _ids=tuple(ids), _h=handles) -> None:
                for cid in _ids:
                    _h.notifier.send(text, chat_id=cid, level="CRITICAL")

            stale_watcher = TraderStaleWatcher(data_dir=data_dir, notify=_stale_notify)

            def _stale_loop(_w=stale_watcher, _gen=stale_stop) -> None:
                while not stop.wait(1.0) and not _gen.is_set():
                    try:
                        _w.tick()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("trader stale watcher failed: %s", exc)

            stale_thread = threading.Thread(target=_stale_loop, name="trader-stale", daemon=True)
            stale_thread.start()

            logger.info("telegram-worker: polling getUpdates")

            while not stop.is_set():
                if reload.wait(1.0):
                    reload.clear()
                    stale_stop.set()
                    break
    finally:
        stop.set()
        if poll_thread and poll_thread.is_alive():
            poll_thread.join(timeout=5.0)
        if digest_thread and digest_thread.is_alive():
            digest_thread.join(timeout=5.0)
        if stale_thread and stale_thread.is_alive():
            stale_thread.join(timeout=5.0)
        if handles is not None:
            try:
                handles.poll.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            pass
        logger.info("telegram-worker: stopped")
