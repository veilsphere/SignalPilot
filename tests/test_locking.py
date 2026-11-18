"""Phase 0: single-instance file lock."""

from __future__ import annotations

from pathlib import Path

import pytest

from signalpilot.locking import InstanceLock, InstanceLockError


def test_second_process_cannot_acquire(tmp_path: Path) -> None:
    db = tmp_path / "signalpilot.db"
    first = InstanceLock(db)
    first.acquire()
    try:
        second = InstanceLock(db, timeout=0.05)
        with pytest.raises(InstanceLockError, match="already running"):
            second.acquire()
    finally:
        first.release()


def test_lock_released_allows_reacquire(tmp_path: Path) -> None:
    db = tmp_path / "signalpilot.db"
    with InstanceLock(db):
        pass
    with InstanceLock(db):
        pass
