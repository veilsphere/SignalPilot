"""Phase 0: live mode requires --i-understand-the-risks."""

from __future__ import annotations

from pathlib import Path

import pytest

from typer.testing import CliRunner

from signalpilot.cli import app
from signalpilot.config import Mode

runner = CliRunner()


def test_help_works() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "SignalPilot" in result.stdout or "execution-only" in result.stdout.lower()


def test_live_without_flag_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "live.yaml"
    cfg.write_text("mode: live\n", encoding="utf-8")
    result = runner.invoke(app, ["start", "--config", str(cfg)])
    assert result.exit_code == 2
    assert "i-understand-the-risks" in result.output


def test_live_with_flag_accepted(tmp_path: Path) -> None:
    """Risk flag clears the live gate; next hard stop is trade-only key confirm."""
    cfg = tmp_path / "live.yaml"
    cfg.write_text("mode: live\n", encoding="utf-8")
    result = runner.invoke(
        app,
        ["start", "--config", str(cfg), "--i-understand-the-risks", "--once"],
    )
    assert "Refusing to run in live mode without" not in result.output
    assert result.exit_code == 2
    assert "i_confirm_no_withdrawal_permission" in result.output
    assert Mode.live.value not in result.output or "withdrawal" in result.output.lower()


def test_paper_start_without_flag_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Do not load the developer checkout .env or a real MTB/Telegram token.
    # That can hang --once on a network poll or collide with a live getUpdates owner.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    for var in (
        "SIGNALPILOT_MTB_API_KEY",
        "MTB_API_KEY",
        "SIGNALPILOT_TELEGRAM_BOT_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    # Paper --once must not pick up an operator keyring entry and hang on MTB.
    monkeypatch.setattr("signalpilot.secrets._from_keyring", lambda name: None)
    cfg = tmp_path / "paper.yaml"
    # Isolate sqlite/lock under tmp so parallel runs do not collide.
    cfg.write_text(
        f"mode: paper\ndata_dir: {tmp_path.as_posix()}\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["start", "--config", str(cfg), "--once"])
    assert result.exit_code == 0, result.output
    assert "mode=paper" in result.output


def test_cli_pause_resume_stop_are_honest() -> None:
    for cmd in ("pause", "resume", "stop"):
        result = runner.invoke(app, [cmd])
        assert result.exit_code == 2, result.output
        assert "not implemented" in result.output.lower()
        assert "dashboard" in result.output.lower() or "telegram" in result.output.lower()
        assert "stub (Phase 4)" not in result.output
