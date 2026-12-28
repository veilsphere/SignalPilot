"""UI/UX pass: routes, operator bar, Telegram confirm protocol."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.config import load_config
from signalpilot.emergency.engine import EmergencyLevel
from signalpilot.exchange.paper import PaperBroker
from signalpilot.execution.manager import ExecutionManager
from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import english_keys, t
from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.telegram_bridge import execution_control_for
from signalpilot.storage import db as storage
from tests.gui_login_helpers import ensure_gui_password_and_login


@pytest.fixture
def gui_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    app = create_app(
        host="127.0.0.1",
        root=tmp_path,
        config_path=tmp_path / "configs" / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=tmp_path / "data",
        default_lang="en",
    )
    client = TestClient(app)
    ensure_gui_password_and_login(client, tmp_path / "data")
    return client


def test_system_positions_returns_200(gui_client: TestClient) -> None:
    r = gui_client.get("/system/positions")
    assert r.status_code == 200
    assert t("intro_positions", "en") in r.text


def test_operator_bar_idle_paper_colors_are_not_alarms(gui_client: TestClient) -> None:
    """Idle paper: safety level 0 and idle entry gate must not look like emergencies."""
    import re

    r = gui_client.get("/")
    assert r.status_code == 200
    html = r.text
    m = re.search(
        r'data-emerg-level="0"[^>]*class="pill ([^"]+)"|class="pill ([^"]+)"[^>]*data-emerg-level="0"',  # noqa: E501
        html,
    )
    assert m, "safety level 0 pill not found"
    classes = (m.group(1) or m.group(2)).split()
    assert "danger" not in classes
    assert "connected" in classes
    blocked = re.search(
        r'data-entry-gate="blocked"[^>]*class="pill ([^"]+)"|class="pill ([^"]+)"[^>]*data-entry-gate="blocked"',  # noqa: E501
        html,
    )
    opened = re.search(
        r'data-entry-gate="open"[^>]*class="pill ([^"]+)"|class="pill ([^"]+)"[^>]*data-entry-gate="open"',  # noqa: E501
        html,
    )
    if blocked:
        bclasses = (blocked.group(1) or blocked.group(2)).split()
        assert "warning" not in bclasses
        assert "danger" not in bclasses
        assert "neutral" in bclasses
    else:
        assert opened, "entry gate pill not found"
    neutral_stops = re.search(
        r'data-protected-ratio="0/0"[^>]*class="pill ([^"]+)"|class="pill ([^"]+)"[^>]*data-protected-ratio="0/0"',  # noqa: E501
        html,
    )
    assert neutral_stops, "protected ratio pill not found"
    sclasses = (neutral_stops.group(1) or neutral_stops.group(2)).split()
    assert "danger" not in sclasses
    assert "neutral" in sclasses


def test_operator_bar_present_no_live_toggle(gui_client: TestClient) -> None:
    r = gui_client.get("/")
    assert r.status_code == 200
    html = r.text
    assert "sp-safety-bar" in html
    assert "shell" in html
    assert "nav_overview" not in html
    assert "sp-nav-accordion" in html
    assert t("nav_dashboard", "en") in html
    assert "pulse-live" not in html
    assert t("emergency_confirm_l2_phrase", "en") not in html


_PRO_ROUTES = (
    "/",
    "/setup",
    "/mode",
    "/risk",
    "/filters",
    "/logs",
    "/system/health",
    "/system/signals",
    "/system/positions",
    "/system/queue",
    "/system/guardian",
    "/system/regime",
)


def test_pro_routes_200_without_simple_wizard(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    for path in _PRO_ROUTES:
        r = gui_client.get(path)
        assert r.status_code == 200, path
        assert t("simple_hero_title", "en") not in r.text
        assert 'id="simple-start-form"' not in r.text
        assert t("nav_overview", "en") in r.text or t("nav_operations", "en") in r.text


_PRO_HELP_ROUTES = (
    ("/", "pro_help_overview"),
    ("/mode", "pro_help_mode"),
    ("/risk", "pro_help_risk"),
    ("/filters", "pro_help_filters"),
    ("/logs", "pro_help_logs"),
    ("/system/health", "pro_help_health"),
    ("/system/emergency", "pro_help_emergency"),
    ("/system/regime", "pro_help_regime"),
    ("/system/positions", "pro_help_positions"),
    ("/system/signals", "pro_help_signals"),
)


@pytest.mark.parametrize("path,help_key", _PRO_HELP_ROUTES)
def test_pro_pages_include_operator_help(gui_client: TestClient, path: str, help_key: str) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.get(path)
    assert r.status_code == 200
    assert t(help_key, "en") in r.text
    assert "pro-help-callout" in r.text
    assert "sp-pro-shell" in r.text


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/system/emergency",
        "/system/unknown",
        "/system/guardian",
        "/system/orders",
        "/system/health",
    ],
)
def test_system_pages_extend_base(gui_client: TestClient, path: str) -> None:
    r = gui_client.get(path)
    assert r.status_code == 200
    assert t("app_title", "en") in r.text
    assert "sp-safety-bar" in r.text


def test_ui_i18n_keys_in_catalog() -> None:
    needed = {
        "operator_pause_l1",
        "emergency_confirm_l2_phrase",
        "telegram_resume_blocked",
        "nav_overview",
    }
    keys = english_keys()
    assert needed <= keys


def test_telegram_emergency_confirm_expires() -> None:
    bot = TelegramNotifier(token=None, allowed_chat_ids=[42])
    out = bot.handle_command("/emergency", chat_id=42)
    assert "confirm" in out.text.lower() or "/confirm" in out.text
    bot._pending_confirm[42]["expires"] = time.monotonic() - 1
    assert bot.consume_confirm(42, bot._pending_confirm.get(42, {}).get("token", "x")) == ""


def test_telegram_emergency_double_confirm_idempotent(tmp_path: Path) -> None:
    cfg = load_config(overrides={"mode": "paper"})
    conn = storage.connect(tmp_path / "tg.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, PaperBroker(), conn)
    mgr.start()
    bot = TelegramNotifier(
        token=None, allowed_chat_ids=[1], execution_control=execution_control_for(mgr)
    )
    import re

    first = bot.handle_command("/emergency", chat_id=1)
    assert "/confirm" in first.text
    token = re.search(r"<code>([a-zA-Z0-9]+)</code>", first.text).group(1)  # type: ignore[union-attr]
    msg1 = bot.handle_command(f"/confirm {token}", chat_id=1)
    assert "emergency" in msg1.text.lower()
    second = bot.handle_command("/emergency", chat_id=1)
    token2 = re.search(r"<code>([a-zA-Z0-9]+)</code>", second.text).group(1)  # type: ignore[union-attr]
    msg2 = bot.handle_command(f"/confirm {token2}", chat_id=1)
    assert "noop" in msg2.text.lower() or "not upgraded" in msg2.text.lower()
    conn.close()


def test_telegram_resume_blocked_on_l2(tmp_path: Path) -> None:
    cfg = load_config(overrides={"mode": "paper"})
    conn = storage.connect(tmp_path / "l2.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, PaperBroker(), conn)
    mgr.emergency.trigger(EmergencyLevel.level_2, reason="t", trigger_key="test:l2")
    bot = TelegramNotifier(
        token=None, allowed_chat_ids=[1], execution_control=execution_control_for(mgr)
    )
    intro = bot.handle_command("/resume", chat_id=1)
    assert intro.reply_markup
    tok = bot._pending_confirm[1]["token"]
    out = bot.handle_command(f"/confirm {tok}", chat_id=1)
    assert t("telegram_resume_blocked", "en") == out.text
    conn.close()
