"""Single-instance file lock next to the sqlite database."""

from __future__ import annotations

import os
from pathlib import Path

from filelock import FileLock, Timeout


class InstanceLockError(RuntimeError):
    """Raised when another SignalPilot process already holds the lock."""


class InstanceLock:
    """Exclusive lock so a second process exits with a clear error."""

    def __init__(self, db_path: Path, *, timeout: float = 0.1) -> None:
        self.db_path = Path(db_path)
        self.lock_path = self.db_path.with_suffix(self.db_path.suffix + ".lock")
        self.pid_path = Path(f"{self.lock_path}.pid")
        self._timeout = timeout
        self._lock = FileLock(str(self.lock_path))
        self._acquired = False

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def _read_owner_pid(self) -> int | None:
        if not self.pid_path.is_file():
            return None
        try:
            return int(self.pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def _write_owner_pid(self) -> None:
        self.pid_path.write_text(str(os.getpid()), encoding="utf-8")

    def _clear_owner_pid(self) -> None:
        try:
            self.pid_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _break_stale_lock(self) -> None:
        owner = self._read_owner_pid()
        if owner is not None and self._pid_alive(owner):
            return
        try:
            self._lock.release(force=True)
        except Exception:
            pass
        self._clear_owner_pid()

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._lock.acquire(timeout=self._timeout)
        except Timeout as exc:
            self._break_stale_lock()
            try:
                self._lock.acquire(timeout=self._timeout)
            except Timeout:
                owner = self._read_owner_pid()
                raise InstanceLockError(
                    f"Another SignalPilot process is already running "
                    f"(lock file: {self.lock_path}, pid={owner}). Stop it first."
                ) from exc
        self._write_owner_pid()
        self._acquired = True

    def release(self) -> None:
        if self._acquired:
            self._lock.release()
            self._clear_owner_pid()
            self._acquired = False

    def __enter__(self) -> InstanceLock:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()
