"""Trader heartbeat write/read and GUI staleness helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from signalpilot.execution.trader_heartbeat import (
    STALE_SECONDS,
    heartbeat_age_seconds,
    heartbeat_path,
    read_heartbeat,
    write_heartbeat,
)


def test_heartbeat_roundtrip(tmp_path: Path) -> None:
    path = heartbeat_path(tmp_path)
    payload = {"ts": datetime.now(UTC).isoformat(), "pid": 1, "mode": "paper", "open_positions": 0}
    write_heartbeat(path, payload)
    got = read_heartbeat(path)
    assert got is not None
    assert got["mode"] == "paper"
    assert got["pid"] == 1


def test_heartbeat_age_and_stale(tmp_path: Path) -> None:
    path = heartbeat_path(tmp_path)
    old = datetime.now(UTC) - timedelta(seconds=STALE_SECONDS + 10)
    write_heartbeat(path, {"ts": old.isoformat(), "pid": 1, "mode": "live"})
    age = heartbeat_age_seconds(path)
    assert age is not None and age > STALE_SECONDS
