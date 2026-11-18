"""Phase 0: live mode requires --i-understand-the-risks."""

from __future__ import annotations

from pathlib import Path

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
    cfg = tmp_path / "live.yaml"
    cfg.write_text("mode: live\n", encoding="utf-8")
    result = runner.invoke(
        app,
        ["start", "--config", str(cfg), "--i-understand-the-risks"],
    )
    assert result.exit_code == 0
    assert Mode.live.value in result.output


def test_paper_start_without_flag_ok(tmp_path: Path) -> None:
    cfg = tmp_path / "paper.yaml"
    cfg.write_text("mode: paper\n", encoding="utf-8")
    result = runner.invoke(app, ["start", "--config", str(cfg)])
    assert result.exit_code == 0
