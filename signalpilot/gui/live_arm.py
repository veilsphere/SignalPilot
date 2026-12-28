"""Ephemeral live-start gate file (under data/, gitignored tree)."""

from __future__ import annotations

from pathlib import Path

LIVE_ARM_FILENAME = "live_start_armed"


def live_arm_path(data_dir: Path) -> Path:
    return Path(data_dir) / LIVE_ARM_FILENAME


def arm_live_start(data_dir: Path) -> None:
    path = live_arm_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("armed\n", encoding="utf-8")


def disarm_live_start(data_dir: Path) -> None:
    try:
        live_arm_path(data_dir).unlink(missing_ok=True)
    except OSError:
        pass


def is_live_armed(data_dir: Path) -> bool:
    return live_arm_path(data_dir).is_file()
