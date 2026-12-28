"""Atomic trader liveness file for dashboard and telegram-worker checks."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

HEARTBEAT_FILENAME = "trader_heartbeat.json"
STALE_SECONDS = 180.0


def heartbeat_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / HEARTBEAT_FILENAME


def write_heartbeat(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    tmp.write_text(data, encoding="utf-8")
    tmp.replace(path)


def read_heartbeat(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("heartbeat read failed: %s", exc)
        return None


def heartbeat_age_seconds(path: Path, *, now: datetime | None = None) -> float | None:
    hb = read_heartbeat(path)
    if not hb:
        return None
    ts = hb.get("ts")
    if not ts:
        return None
    try:
        written = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if written.tzinfo is None:
        written = written.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    return max(0.0, (current - written).total_seconds())


def build_payload(
    *,
    mode: str,
    manager: Any,
    reconciler: Any | None = None,
) -> dict[str, Any]:
    conn = manager.conn
    open_n = len(storage.list_open_positions(conn)) if conn is not None else 0  # type: ignore[name-defined]
    rec: dict[str, Any] = {}
    if reconciler is not None:
        rec = {
            "last_mtb_ok_at": reconciler.last_mtb_ok_at,
            "last_mtb_error": reconciler.last_mtb_error,
            "consecutive_mtb_failures": reconciler.consecutive_mtb_failures,
            "reconciler_last_run_at": reconciler.reconciler_last_run_at,
        }
    return {
        "ts": datetime.now(UTC).isoformat(),
        "pid": os.getpid(),
        "mode": mode,
        "open_positions": open_n,
        **rec,
    }
