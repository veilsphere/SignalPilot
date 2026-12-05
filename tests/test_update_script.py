"""Dry-run coverage for one-command update scripts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_update_sh_dry_run() -> None:
    script = ROOT / "scripts" / "update.sh"
    assert script.is_file()
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["bash", str(script), "--dry-run", "--skip-tests", "--skip-restart"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 0, out
    assert "DRY-RUN: git fetch" in out
    assert "DRY-RUN: git pull" in out
    assert "preserving existing .env" in out or "no .env present" in out
    assert "never overwritten" in out or "never written" in out
    assert "No exchange orders were sent" in out
    assert "positions" in out.lower()


def test_update_ps1_mentions_safety_invariants() -> None:
    text = (ROOT / "scripts" / "update.ps1").read_text(encoding="utf-8")
    assert "Never touches .env" in text or "never overwritten" in text.lower()
    assert "DryRun" in text
    assert "re-adopted" in text.lower() or "re-adopt" in text.lower()
    assert "SkipRestart" in text


def test_update_sh_is_executable_bit_or_bashable() -> None:
    script = ROOT / "scripts" / "update.sh"
    assert script.read_text(encoding="utf-8").startswith("#!")
    assert "signalpilot-trader" in script.read_text(encoding="utf-8")
    assert "docker compose" in script.read_text(encoding="utf-8")
    assert ".env" in script.read_text(encoding="utf-8")
