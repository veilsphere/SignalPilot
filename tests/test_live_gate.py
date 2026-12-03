"""Phase 0: live mode requires --i-understand-the-risks."""

from __future__ import annotations

import time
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


def test_cli_stop_is_honest() -> None:
    result = runner.invoke(app, ["stop"])
    assert result.exit_code == 2, result.output
    assert "not implemented" in result.output.lower()
    assert "dashboard" in result.output.lower() or "telegram" in result.output.lower()
    assert "stub (Phase 4)" not in result.output


def test_cli_pause_resume_stop_all(tmp_path: Path) -> None:
    cfg = tmp_path / "p.yaml"
    cfg.write_text(f"mode: paper\ndata_dir: {tmp_path.as_posix()}\n", encoding="utf-8")
    paused = runner.invoke(app, ["pause", "--config", str(cfg)])
    assert paused.exit_code == 0, paused.output
    assert "paused" in paused.output.lower()
    resumed = runner.invoke(app, ["resume", "--config", str(cfg)])
    assert resumed.exit_code == 0, resumed.output
    assert "resumed" in resumed.output.lower()
    stopped = runner.invoke(app, ["stop-all", "--config", str(cfg)])
    assert stopped.exit_code == 0, stopped.output
    assert "halted=True" in stopped.output
    assert "signalpilot resume" in stopped.output


def test_paper_once_skips_telegram_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    monkeypatch.setenv("SIGNALPILOT_TELEGRAM_BOT_TOKEN", "test-bot-token")
    monkeypatch.delenv("SIGNALPILOT_MTB_API_KEY", raising=False)
    monkeypatch.delenv("MTB_API_KEY", raising=False)
    monkeypatch.setattr("signalpilot.secrets._from_keyring", lambda name: None)

    def _boom(*_a, **_k):  # pragma: no cover - must not be called
        raise AssertionError("Telegram poll must not start on start --once")

    monkeypatch.setattr("signalpilot.notify.telegram_poll.TelegramPollService", _boom)
    cfg = tmp_path / "paper.yaml"
    cfg.write_text(
        f"mode: paper\ndata_dir: {tmp_path.as_posix()}\n"
        "notifications:\n  enabled: true\n  telegram: true\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["start", "--config", str(cfg), "--once"])
    assert result.exit_code == 0, result.output
    assert "mode=paper" in result.output


def test_paper_once_offline_smoke_with_mtb_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Paper --once with an MTB key must poll on a worker thread without sqlite thread errors."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    monkeypatch.setenv("SIGNALPILOT_MTB_API_KEY", "mtb_offline_test")
    for var in ("SIGNALPILOT_TELEGRAM_BOT_TOKEN", "MTB_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("signalpilot.secrets._from_keyring", lambda name: None)

    from signalpilot.signals.models import SignalListPage

    class OfflineClient:
        def __init__(self, *a: object, **k: object) -> None:
            self.closed = False

        def list_signals_page(self, **k: object) -> SignalListPage:
            return SignalListPage(items=[], next_cursor=None, has_more=False, server_time=None)

        def iter_signal_pages(self, **k: object) -> list[SignalListPage]:
            return [self.list_signals_page()]

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr("signalpilot.cli.MtbClient", OfflineClient)
    cfg = tmp_path / "paper.yaml"
    cfg.write_text(f"mode: paper\ndata_dir: {tmp_path.as_posix()}\n", encoding="utf-8")
    result = runner.invoke(app, ["start", "--config", str(cfg), "--once"])
    assert result.exit_code == 0, result.output
    assert "mode=paper" in result.output
    assert "SQLite objects created in a thread" not in (result.output or "")
    assert "SQLite objects created in a thread" not in (result.stdout or "")


def test_paper_once_times_out_instead_of_hanging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    monkeypatch.setenv("SIGNALPILOT_MTB_API_KEY", "mtb_live_test")
    for var in ("SIGNALPILOT_TELEGRAM_BOT_TOKEN", "MTB_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("signalpilot.secrets._from_keyring", lambda name: None)
    monkeypatch.setattr("signalpilot.cli.ONCE_POLL_TIMEOUT_SECONDS", 0.2)

    class FakeClient:
        def __init__(self, *a: object, **k: object) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def _hang(self, *, once: bool = False, **k: object):  # noqa: ANN001
        time.sleep(5)
        return []

    monkeypatch.setattr("signalpilot.cli.MtbClient", FakeClient)
    monkeypatch.setattr("signalpilot.cli.SignalPoller.watch", _hang)
    cfg = tmp_path / "paper.yaml"
    cfg.write_text(f"mode: paper\ndata_dir: {tmp_path.as_posix()}\n", encoding="utf-8")
    result = runner.invoke(app, ["start", "--config", str(cfg), "--once"])
    assert result.exit_code == 1, result.output
    assert "timed out" in result.output.lower()

