"""Telegram worker start/stop via BotController and the systemd trader unit."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from signalpilot.config import AppConfig, Mode
from signalpilot.gui.live_arm import arm_live_start, is_live_armed
from signalpilot.gui.trader_systemd import UnitProbe
from signalpilot.notify.telegram import CMD_WORKER_START, TelegramNotifier
from signalpilot.notify.telegram_gui_control import GuiTelegramControl
from signalpilot.gui.i18n import t


def _control(tmp_path: Path, mode: Mode) -> GuiTelegramControl:
    cfg = AppConfig(mode=mode, db_path=tmp_path / "sp.db")
    return GuiTelegramControl(
        cfg=cfg,
        data_dir=tmp_path,
        config_path=tmp_path / "local.yaml",
        root=tmp_path,
    )


def test_telegram_unit_file_can_see_and_control_trader() -> None:
    unit = Path("packaging/signalpilot-telegram.service").read_text(encoding="utf-8")
    trader = Path("packaging/signalpilot-trader.service").read_text(encoding="utf-8")
    gui = Path("packaging/signalpilot.service").read_text(encoding="utf-8")
    assert "SIGNALPILOT_TRADER_UNIT=signalpilot-trader.service" in unit
    assert "NoNewPrivileges=true" not in unit
    assert "NoNewPrivileges=true" in trader
    assert "NoNewPrivileges=true" not in gui


def test_unarmed_live_start_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    ctl = _control(tmp_path, Mode.live)
    with patch("signalpilot.gui.botctl.unit_start") as start:
        ok, reason = ctl.start_worker()
        start.assert_not_called()
    assert ok is False
    assert reason == "live_refused"
    assert not is_live_armed(tmp_path)


def test_armed_live_start_uses_trader_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    arm_live_start(tmp_path)
    ctl = _control(tmp_path, Mode.live)
    with patch("signalpilot.gui.botctl.unit_start", return_value=True) as start:
        with patch("signalpilot.gui.botctl.unit_is_running") as probe:
            probe.side_effect = [
                UnitProbe(running=False, active_state="inactive"),  # already-running check
                UnitProbe(running=False, active_state="inactive"),  # BotController.start current
                UnitProbe(running=True, active_state="active"),  # BotController.start return
                UnitProbe(running=True, active_state="active"),
            ]
            ok, reason = ctl.start_worker()
    start.assert_called_once_with("signalpilot-trader.service")
    assert ok is True
    assert reason == "started"


def test_stop_works_in_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    arm_live_start(tmp_path)
    ctl = _control(tmp_path, Mode.live)
    with patch("signalpilot.gui.botctl.unit_stop", return_value=True) as stop:
        with patch("signalpilot.gui.botctl.unit_is_running") as probe:
            probe.return_value = UnitProbe(running=False, active_state="inactive")
            assert ctl.stop_worker() is True
    stop.assert_called_once_with("signalpilot-trader.service")


def test_start_failed_is_honest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    ctl = _control(tmp_path, Mode.paper)
    with patch("signalpilot.gui.botctl.unit_start", return_value=False):
        with patch("signalpilot.gui.botctl.unit_is_running") as probe:
            probe.return_value = UnitProbe(running=False, active_state="failed")
            ok, reason = ctl.start_worker()
    assert ok is False
    assert reason == "start_failed"


def test_status_sees_running_unit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    ctl = _control(tmp_path, Mode.live)
    with patch("signalpilot.gui.trader_systemd.subprocess.run") as run:
        run.return_value = type("R", (), {"returncode": 0, "stdout": "active\n", "stderr": ""})()
        assert ctl.bot_running() is True
    argv = run.call_args.args[0]
    assert argv[:3] == ["systemctl", "is-active", "--"]
    assert "sudo" not in argv


def test_notifier_allows_confirm_when_live_armed() -> None:
    class Ctl:
        def live_start_blocked(self) -> bool:
            return False

        def start_worker(self) -> tuple[bool, str]:
            return True, "started"

    bot = TelegramNotifier(
        token=None,
        allowed_chat_ids=[1],
        context_provider=lambda: {
            "mode": "live",
            "bot_running": False,
            "live_armed": True,
            "process_state": "stopped",
        },
        execution_control=Ctl(),
    )
    intro = bot.handle_command(CMD_WORKER_START, chat_id=1)
    assert t("telegram_live_start_refused", "en") not in intro.text
    assert intro.reply_markup is not None
    tok = bot.issue_confirm_token(1, CMD_WORKER_START)
    applied = bot.handle_command(f"/confirm {tok}", chat_id=1)
    assert t("telegram_started", "en") in applied.text
    assert "Worker:" in applied.text or "worker" in applied.text.lower()


def test_notifier_failed_start_is_not_false_started() -> None:
    class Ctl:
        def live_start_blocked(self) -> bool:
            return False

        def start_worker(self) -> tuple[bool, str]:
            return False, "start_failed"

    bot = TelegramNotifier(
        token=None,
        allowed_chat_ids=[1],
        context_provider=lambda: {"mode": "paper", "bot_running": False, "process_state": "failed"},
        execution_control=Ctl(),
    )
    tok = bot.issue_confirm_token(1, CMD_WORKER_START)
    applied = bot.handle_command(f"/confirm {tok}", chat_id=1)
    assert t("telegram_start_failed", "en") in applied.text
    assert t("telegram_started", "en") not in applied.text


def test_stop_then_start_keeps_existing_live_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIGNALPILOT_TRADER_UNIT", "signalpilot-trader.service")
    arm_live_start(tmp_path)
    ctl = _control(tmp_path, Mode.live)
    with patch("signalpilot.gui.botctl.unit_stop", return_value=True):
        with patch("signalpilot.gui.botctl.unit_is_running") as probe:
            probe.return_value = UnitProbe(running=False, active_state="inactive")
            assert ctl.stop_worker() is True
    assert is_live_armed(tmp_path)
    with patch("signalpilot.gui.botctl.unit_start", return_value=True) as start:
        with patch("signalpilot.gui.botctl.unit_is_running") as probe:
            probe.side_effect = [
                UnitProbe(running=False, active_state="inactive"),
                UnitProbe(running=False, active_state="inactive"),
                UnitProbe(running=True, active_state="active"),
            ]
            ok, reason = ctl.start_worker()
    start.assert_called_once_with("signalpilot-trader.service")
    assert ok is True
    assert reason == "started"
    assert is_live_armed(tmp_path)
