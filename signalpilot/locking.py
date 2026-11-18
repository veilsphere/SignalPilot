"""Single-instance file lock next to the sqlite database."""

from __future__ import annotations

from pathlib import Path

from filelock import FileLock, Timeout


class InstanceLockError(RuntimeError):
    """Raised when another SignalPilot process already holds the lock."""


class InstanceLock:
    """Exclusive lock so a second process exits with a clear error."""

    def __init__(self, db_path: Path, *, timeout: float = 0.1) -> None:
        self.db_path = Path(db_path)
        self.lock_path = self.db_path.with_suffix(self.db_path.suffix + ".lock")
        self._timeout = timeout
        self._lock = FileLock(str(self.lock_path))
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._lock.acquire(timeout=self._timeout)
        except Timeout as exc:
            raise InstanceLockError(
                f"Another SignalPilot process is already running "
                f"(lock file: {self.lock_path}). Stop it first, or remove the "
                f"stale lock only if you are sure no other instance is alive."
            ) from exc
        self._acquired = True

    def release(self) -> None:
        if self._acquired:
            self._lock.release()
            self._acquired = False

    def __enter__(self) -> InstanceLock:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()
