"""Optional systemd backend for the trading worker unit (mockable in tests)."""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

ENV_TRADER_CTL = "SIGNALPILOT_TRADER_CTL"
DEFAULT_TRADER_CTL = "/usr/local/bin/signalpilot-trader-ctl"


@dataclass(frozen=True)
class UnitProbe:
    running: bool
    active_state: str = "unknown"


def trader_ctl_path() -> Path:
    raw = (os.environ.get(ENV_TRADER_CTL) or DEFAULT_TRADER_CTL).strip()
    return Path(raw)


def _ctl_argv(*args: str) -> list[str]:
    ctl = trader_ctl_path()
    if os.geteuid() == 0:
        return [str(ctl), *args]
    return ["sudo", "-n", str(ctl), *args]


_ACTIVE_STATES = frozenset({"active", "activating", "reloading", "deactivating"})


def _probe_from_proc(proc: subprocess.CompletedProcess[str]) -> UnitProbe | None:
    state = (proc.stdout or "").strip()
    if state:
        return UnitProbe(running=state in _ACTIVE_STATES, active_state=state)
    return None


def unit_is_running(unit: str) -> UnitProbe:
    """Prefer unprivileged systemctl so NoNewPrivileges cannot hide a running unit."""
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", "--", unit],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        probe = _probe_from_proc(proc)
        if probe is not None:
            return probe
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("systemctl is-active failed: %s", exc)

    try:
        proc = subprocess.run(
            _ctl_argv("is-active", unit),
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("trader unit is-active failed: %s", exc)
        return UnitProbe(running=False, active_state="error")
    probe = _probe_from_proc(proc)
    if probe is not None:
        return probe
    err = (proc.stderr or "").strip()
    if err:
        logger.warning("trader unit is-active exit=%s stderr=%s", proc.returncode, err[:200])
    return UnitProbe(running=False, active_state="error")


def unit_start(unit: str) -> bool:
    try:
        proc = subprocess.run(
            _ctl_argv("start", unit),
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("trader unit start failed: %s", exc)
        return False
    if proc.returncode != 0:
        logger.warning(
            "trader unit start exit=%s stderr=%s",
            proc.returncode,
            (proc.stderr or "").strip()[:200],
        )
    return proc.returncode == 0


def unit_stop(unit: str) -> bool:
    try:
        proc = subprocess.run(
            _ctl_argv("stop", unit),
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("trader unit stop failed: %s", exc)
        return False
    if proc.returncode != 0:
        logger.warning(
            "trader unit stop exit=%s stderr=%s",
            proc.returncode,
            (proc.stderr or "").strip()[:200],
        )
    return proc.returncode == 0


def unit_journal_tail(unit: str, *, max_lines: int = 200) -> str:
    try:
        proc = subprocess.run(
            _ctl_argv("logs", unit, str(max_lines)),
            capture_output=True,
            text=True,
            timeout=60.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "").strip()
    return (proc.stdout or "").strip()
