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