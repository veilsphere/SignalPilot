"""GUI TelegramOperatorService respects poll owner env."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from signalpilot.notify.telegram_operator import TelegramOperatorService


def test_gui_skips_poll_when_worker_owns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_TELEGRAM_POLL_OWNER", "worker")
    root = tmp_path
    data = tmp_path / "data"
    cfg = tmp_path / "configs" / "local.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        "mode: paper\nnotifications:\n  enabled: true\n  telegram: true\n"
        "  telegram_chat_ids: [1]\n  telegram_reporting: false\n",
        encoding="utf-8",
    )
    svc = TelegramOperatorService(root=root, config_path=cfg, data_dir=data)
    with patch("signalpilot.notify.telegram_operator.build_telegram_runtime") as build:
        build.return_value = None
        svc.reload()
        build.assert_called()
    assert svc._poll_thread is None
