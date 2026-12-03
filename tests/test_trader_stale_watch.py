"""Trader stale watcher alert-once behavior."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from signalpilot.execution.trader_heartbeat import STALE_SECONDS, write_heartbeat, heartbeat_path
from signalpilot.notify.trader_stale_watch import TraderStaleWatcher


def test_stale_alert_once_and_recovery(tmp_path: Path) -> None:
    sent: list[str] = []
    clock = {"t": 0.0}

    def mono() -> float:
        return clock["t"]

    path = heartbeat_path(tmp_path)
    stale_ts = datetime.now(UTC) - timedelta(seconds=STALE_SECONDS + 5)
    write_heartbeat(path, {"ts": stale_ts.isoformat(), "pid": 1, "mode": "live"})

    with patch(
        "signalpilot.notify.trader_stale_watch.BotController"
    ) as botctl:
        botctl.return_value.status.return_value.running = True
        w = TraderStaleWatcher(
            data_dir=tmp_path,
            notify=sent.append,
            check_interval_s=0.0,
            clock=mono,
        )
        w.tick()
        assert len(sent) == 1
        w.tick()
        assert len(sent) == 1
        write_heartbeat(path, {"ts": datetime.now(UTC).isoformat(), "pid": 1, "mode": "live"})
        clock["t"] = 60.0
        w.tick()
        assert len(sent) == 2
        assert "recovered" in sent[1].lower()