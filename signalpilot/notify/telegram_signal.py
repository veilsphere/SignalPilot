"""Signal the dedicated telegram-worker process (SIGHUP reload)."""

from __future__ import annotations

import logging
import os
import signal
from pathlib import Path

logger = logging.getLogger(__name__)

TELEGRAM_WORKER_PID_NAME = "telegram_worker.pid"


def telegram_worker_pid_path(data_dir: Path) -> Path:
    return Path(data_dir) / TELEGRAM_WORKER_PID_NAME


def signal_telegram_worker_reload(data_dir: Path) -> bool:
    path = telegram_worker_pid_path(data_dir)
    if not path.is_file():
        return False
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, signal.SIGHUP)
        return True
    except (ProcessLookupError, PermissionError) as exc:
        logger.info("telegram-worker SIGHUP failed pid=%s: %s", pid, exc)
        return False
