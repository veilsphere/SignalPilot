"""GUI /system/telegram page auth, CSRF, and token masking."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import t
from signalpilot.notify.telegram_poll import ENV_TELEGRAM_BOT_TOKEN
from tests.gui_login_helpers import csrf_from_html, ensure_gui_password_and_login


@pytest.fixture(autouse=True)
def _mute_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    from signalpilot.notify import telegram_probe
    from signalpilot.notify.telegram_probe import TelegramProbeResult

    monkeypatch.setattr(
        telegram_probe,
        "probe_bot_token",
        lambda token, transport=None: TelegramProbeResult(ok=True, username="testbot"),
    )
    import signalpilot.gui.telegram_view as telegram_view

    monkeypatch.setattr(
        telegram_view,
        "probe_bot_token",
        lambda token, transport=None: TelegramProbeResult(ok=True, username="testbot"),
    )


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", str(tmp_path / ".env"))
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / ".env").write_text(
        f"{ENV_TELEGRAM_BOT_TOKEN}=123456789:ABCDEFghijklmnopqrstuvwxyz\n", encoding="utf-8"
    )
    cfg = tmp_path / "configs" / "local.yaml"
    cfg.write_text(
        "mode: paper\nnotifications:\n  enabled: true\n  telegram: true\n  telegram_chat_ids: [42]\n",  # noqa: E501
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def client(gui_root: Path) -> TestClient:
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
    )
    return TestClient(app)


def test_unauth_redirects(client: TestClient) -> None:
    r = client.get("/system/telegram", follow_redirects=False)
    assert r.status_code == 303
    assert "/login" in r.headers["location"]
    r2 = client.post("/system/telegram/save", follow_redirects=False)
    assert r2.status_code == 303


def test_page_masks_token(client: TestClient, gui_root: Path) -> None:
    ensure_gui_password_and_login(client, gui_root / "data")
    _transport = httpx.MockTransport(
        lambda req: (
            httpx.Response(200, json={"ok": True, "result": {"username": "testbot"}})
            if req.url.path.endswith("/getMe")
            else httpx.Response(404)
        )
    )
    import signalpilot.gui.telegram_view as tv

    orig = tv.probe_bot_token
    tv.probe_bot_token = lambda token, transport=None: orig(token, transport=transport)
    html = client.get("/system/telegram").text
    assert "ABCDEFghijklmnopqrstuvwxyz" not in html
    assert "123456789:" not in html


def test_csrf_post_redirect(client: TestClient, gui_root: Path) -> None:
    ensure_gui_password_and_login(client, gui_root / "data")
    r = client.post(
        "/system/telegram/save",
        data={"chat_id": "42", "digest_hour": "8", "poll_seconds": "2"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=csrf" in r.headers["location"]


def test_get_post_only_returns_html_303(client: TestClient, gui_root: Path) -> None:
    ensure_gui_password_and_login(client, gui_root / "data")
    r = client.get("/system/telegram/save?error=csrf", follow_redirects=False)
    assert r.status_code == 303
    assert "/system/telegram" in r.headers["location"]


def test_save_validates_chat_id(
    client: TestClient, gui_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ensure_gui_password_and_login(client, gui_root / "data")
    page = client.get("/system/telegram")
    token = csrf_from_html(page.text)
    r = client.post(
        "/system/telegram/save",
        data={
            "csrf_token": token,
            "chat_id": "not-a-number",
            "digest_hour": "8",
            "poll_seconds": "2",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=telegram_chat" in r.headers["location"]


def test_i18n_nav_key(client: TestClient, gui_root: Path) -> None:
    ensure_gui_password_and_login(client, gui_root / "data")
    html = client.get("/system/telegram").text
    assert t("panel_heading_telegram", "en") in html


def test_save_form_includes_csrf(client: TestClient, gui_root: Path) -> None:
    ensure_gui_password_and_login(client, gui_root / "data")
    page = client.get("/system/telegram")
    assert page.status_code == 200
    html = page.text
    token = csrf_from_html(html)
    assert token
    assert f'name="csrf_token" value="{token}"' in html
    assert "ABCDEFghijklmnopqrstuvwxyz" not in html


def test_save_success_keeps_token_masked(client: TestClient, gui_root: Path) -> None:
    ensure_gui_password_and_login(client, gui_root / "data")
    token = csrf_from_html(client.get("/system/telegram").text)
    r = client.post(
        "/system/telegram/save",
        data={
            "csrf_token": token,
            "chat_id": "42",
            "digest_hour": "8",
            "poll_seconds": "2",
            "enabled": "on",
            "telegram_on": "on",
            "reporting_on": "on",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "flash=telegram_saved" in r.headers["location"]
    saved = (gui_root / "configs" / "local.yaml").read_text(encoding="utf-8")
    assert "telegram_chat_ids" in saved
    assert "42" in saved
    env = (gui_root / ".env").read_text(encoding="utf-8")
    # token kept (blank field) and not echoed
    assert "123456789:ABCDEFghijklmnopqrstuvwxyz" in env
    follow = client.get(r.headers["location"])
    assert t("telegram_flash_saved", "en") in follow.text
    assert "ABCDEFghijklmnopqrstuvwxyz" not in follow.text
