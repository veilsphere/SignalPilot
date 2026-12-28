"""Start/stop the SignalPilot bot (subprocess or optional systemd trader unit)."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from signalpilot.config import Mode
from signalpilot.gui.live_arm import arm_live_start, disarm_live_start
from signalpilot.gui.trader_systemd import (
    unit_is_running,
    unit_journal_tail,
    unit_start,
    unit_stop,
)

logger = logging.getLogger(__name__)

PID_NAME = "gui_bot.pid"
LOG_NAME = "bot.log"
ENV_TRADER_UNIT = "SIGNALPILOT_TRADER_UNIT"


@dataclass
class BotStatus:
    running: bool
    pid: int | None = None
    log_path: Path | None = None


ReloadResult = Literal["idle", "reloaded", "reload_failed"]


class BotController:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pid_path = self.data_dir / PID_NAME
        self.log_path = self.data_dir / LOG_NAME
        self._unit = (os.environ.get(ENV_TRADER_UNIT) or "").strip() or None

    def status(self) -> BotStatus:
        if self._unit:
            probe = unit_is_running(self._unit)
            if probe.running:
                return BotStatus(
                    running=True,
                    pid=None,
                    log_path=self.log_path,
                )
            # The detached unit may be installed but not yet adopted. A
            # dashboard-spawned child (gui_bot.pid) can still be the live worker.
        pid = self._read_pid()
        if pid is None:
            return BotStatus(running=False, log_path=self.log_path)
        if self._pid_alive(pid):
            return BotStatus(running=True, pid=pid, log_path=self.log_path)
        self._clear_pid()
        return BotStatus(running=False, log_path=self.log_path)

    def start(
        self,
        config_path: Path,
        *,
        mode: Mode,
        cwd: Path | None = None,
    ) -> BotStatus:
        current = self.status()
        if current.running:
            return current

        if self._unit:
            if mode == Mode.live:
                arm_live_start(self.data_dir)
            else:
                disarm_live_start(self.data_dir)
            unit_start(self._unit)
            time.sleep(0.3)
            return self.status()

        cmd = [sys.executable, "-m", "signalpilot", "start", "--config", str(config_path)]
        if mode == Mode.live:
            arm_live_start(self.data_dir)
            cmd.append("--i-understand-the-risks")
        else:
            disarm_live_start(self.data_dir)

        env = os.environ.copy()

        log_fh = self.log_path.open("a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd is not None else None,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,
            )
        finally:
            log_fh.close()

        self.pid_path.write_text(str(proc.pid) + "\n", encoding="utf-8")
        logger.info("gui started bot pid=%s", proc.pid)
        time.sleep(0.2)
        return self.status()

    def stop(self, *, timeout: float = 8.0) -> BotStatus:
        # Ordinary stop must not clear the first-time LIVE arm file.
        # Telegram/dashboard would otherwise refuse the next start as a
        # first-time gate even after the operator already armed from the
        # dashboard. Non-live start() still disarms when leaving live mode.
        if self._unit:
            unit_stop(self._unit)
            deadline = time.time() + timeout
            while time.time() < deadline:
                current = self.status()
                if not current.running:
                    return current
                time.sleep(0.15)
            return self.status()

        pid = self._read_pid()
        if pid is None:
            return self.status()
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            self._clear_pid()
            return self.status()
        except PermissionError:
            logger.warning("cannot signal bot pid=%s", pid)
            return self.status()

        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._pid_alive(pid):
                break
            time.sleep(0.15)
        if self._pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self._clear_pid()
        logger.info("gui stopped bot pid=%s", pid)
        return self.status()

    def reload_running_trader(
        self,
        config_path: Path,
        *,
        mode: Mode,
        cwd: Path | None = None,
    ) -> ReloadResult:
        """Stop then start when a worker is already running so YAML changes load."""
        if not self.status().running:
            return "idle"
        self.stop()
        if self.status().running:
            return "reload_failed"
        started = self.start(config_path, mode=mode, cwd=cwd)
        if started.running:
            return "reloaded"
        return "reload_failed"

    def read_log_tail(self, *, max_lines: int = 200) -> str:
        if self._unit:
            tail = unit_journal_tail(self._unit, max_lines=max_lines)
            if tail:
                return tail
        if not self.log_path.is_file():
            return ""
        try:
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        return "\n".join(lines[-max_lines:])

    def _read_pid(self) -> int | None:
        if not self.pid_path.is_file():
            return None
        try:
            raw = self.pid_path.read_text(encoding="utf-8").strip()
            return int(raw) if raw else None
        except (OSError, ValueError):
            return None

    def _clear_pid(self) -> None:
        try:
            self.pid_path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
