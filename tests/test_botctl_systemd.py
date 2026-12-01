"""BotController systemd backend (mocked; no real systemctl)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from signalpilot.config import Mode
from signalpilot.gui.botctl import BotController
from signalpilot.gui.live_arm import is_live_armed


def test_systemd_start_arms_live_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    calls: list[str] = []

    def fake_start(unit: str) -> bool:
        calls.append(unit)
        return True

    with patch("signalpilot.gui.botctl.unit_start", fake_start):
        with patch("signalpilot.gui.botctl.unit_is_running") as probe:
            probe.return_value = type("P", (), {"running": False, "active_state": "inactive"})()
            ctl = BotController(tmp_path)
            cfg = tmp_path / "c.yaml"
            cfg.write_text("mode: live\n", encoding="utf-8")
            ctl.start(cfg, mode=Mode.live)
            assert is_live_armed(tmp_path)
    assert calls == ["signalpilot-trader.service"]

def test_status_sees_active_unit_without_sudo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    with patch("signalpilot.gui.trader_systemd.subprocess.run") as run:
        run.return_value = type("R", (), {"returncode": 0, "stdout": "active\n", "stderr": ""})()
        ctl = BotController(tmp_path)
        status = ctl.status()
    assert status.running is True
    argv = run.call_args.args[0]
    assert argv[:3] == ["systemctl", "is-active", "--"]
    assert "sudo" not in argv


def test_start_failed_when_unit_stays_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    with patch("signalpilot.gui.botctl.unit_start", return_value=False):
        with patch("signalpilot.gui.botctl.unit_is_running") as probe:
            probe.return_value = type("P", (), {"running": False, "active_state": "error"})()
            status = BotController(tmp_path).start(tmp_path / "c.yaml", mode=Mode.live)
    assert status.running is False

def test_stop_does_not_disarm_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ordinary stop must keep the first-time LIVE arm file."""
    from signalpilot.gui.live_arm import arm_live_start

    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    arm_live_start(tmp_path)
    with patch("signalpilot.gui.botctl.unit_stop", return_value=True):
        with patch("signalpilot.gui.botctl.unit_is_running") as probe:
            probe.return_value = type("P", (), {"running": False, "active_state": "inactive"})()
            BotController(tmp_path).stop()
    assert is_live_armed(tmp_path)


def test_install_script_does_not_stop_trader() -> None:
    script = Path("install_server.sh").read_text(encoding="utf-8")
    assert "systemctl stop signalpilot-trader.service" not in script
    assert "systemctl disable signalpilot-trader.service" in script
    assert "leaving it running" in script
