"""GUI /risk futures capital settings panel."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from fastapi.testclient import TestClient

from signalpilot.config import Mode, default_config, load_config
from signalpilot.gui.app import create_app
from signalpilot.gui.botctl import BotStatus
from signalpilot.gui.configio import apply_risk_form, risk_settings_are_risky, save_app_config
from tests.gui_login_helpers import ensure_gui_password_and_login


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture
def client(gui_root: Path) -> Iterator[TestClient]:
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    with TestClient(app) as c:
        ensure_gui_password_and_login(c, gui_root / "data")
        yield c


def _csrf(html: str) -> str:
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


def _write_risk_config(path: Path) -> None:
    cfg = default_config()
    data = cfg.model_dump(mode="json")
    data["mode"] = "paper"
    data["leverage"] = 3
    data["margin_mode"] = "isolated"
    data["exchange"] = {
        **data["exchange"],
        "name": "kucoin",
        "market_type": "usdt_swap",
    }
    data["signals"] = {**data["signals"], "follow_api": True}
    data["sizing"] = {**data["sizing"], "mode": "risk_pct", "risk_pct": 0.5}
    data["risk"] = {
        **data["risk"],
        "max_concurrent_positions": 10,
        "max_positions_per_symbol": 1,
        "max_portfolio_risk_pct": 2.0,
        "daily_loss_limit_pct": 3.0,
        "weekly_loss_limit_pct": 5.0,
        "max_drawdown_pct": 8.0,
        "flatten_on_kill": False,
        "on_daily_limit": "stop_new",
    }
    save_app_config(cfg.model_validate(data), path)


def _base_form(csrf: str, **overrides: str | int | float) -> dict[str, str | int | float]:
    base: dict[str, str | int | float] = {
        "csrf_token": csrf,
        "risk_pct": 0.5,
        "leverage": 3,
        "margin_mode": "isolated",
        "max_concurrent_positions": 10,
        "max_positions_per_symbol": 1,
        "max_portfolio_risk_pct": 2.0,
        "daily_loss_limit_pct": 3.0,
        "weekly_loss_limit_pct": 5.0,
        "max_drawdown_pct": 8.0,
        "on_daily_limit": "stop_new",
    }
    base.update(overrides)
    return base


def test_get_risk_shows_current_values(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    r = client.get("/risk")
    assert r.status_code == 200
    assert "application/json" not in r.headers.get("content-type", "")
    text = r.text
    assert 'name="leverage"' in text and 'value="3"' in text
    assert 'name="risk_pct"' in text and 'value="0.5"' in text
    assert 'name="max_portfolio_risk_pct"' in text and 'value="2.0"' in text
    assert 'name="weekly_loss_limit_pct"' in text and 'value="5.0"' in text
    assert 'value="isolated"' in text


def test_post_saves_all_fields_preserves_mode_and_exchange(
    client: TestClient, gui_root: Path
) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    page = client.get("/risk")
    token = _csrf(page.text)
    r = client.post("/risk", data=_base_form(token), follow_redirects=False)
    assert r.status_code == 303
    saved = load_config(cfg_path)
    assert saved.leverage == 3
    assert saved.margin_mode == "isolated"
    assert saved.sizing.risk_pct == 0.5
    assert saved.risk.max_portfolio_risk_pct == 2.0
    assert saved.risk.weekly_loss_limit_pct == 5.0
    assert saved.risk.max_positions_per_symbol == 1
    assert saved.risk.on_daily_limit == "stop_new"
    assert saved.mode == Mode.paper
    assert saved.signals.follow_api is True
    assert saved.exchange.name == "kucoin"


def test_risk_csrf_rejected(client: TestClient, gui_root: Path) -> None:
    _write_risk_config(gui_root / "configs" / "local.yaml")
    r = client.post(
        "/risk",
        data=_base_form("bogus"),
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=csrf" in r.headers["location"]


def test_risky_change_without_confirm_rejected(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    before = cfg_path.read_text(encoding="utf-8")
    page = client.get("/risk")
    token = _csrf(page.text)
    r = client.post(
        "/risk",
        data=_base_form(token, leverage=6),
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=risk_confirm" in r.headers["location"]
    assert cfg_path.read_text(encoding="utf-8") == before


def test_risky_change_with_confirm_writes(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    page = client.get("/risk")
    token = _csrf(page.text)
    r = client.post(
        "/risk",
        data={**_base_form(token, leverage=6), "confirm_risky": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "flash=" in r.headers["location"]
    assert load_config(cfg_path).leverage == 6


def test_safe_tighter_save_without_confirm(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    page = client.get("/risk")
    token = _csrf(page.text)
    r = client.post(
        "/risk",
        data=_base_form(token, max_drawdown_pct=6.0, leverage=2),
        follow_redirects=False,
    )
    assert r.status_code == 303
    saved = load_config(cfg_path)
    assert saved.risk.max_drawdown_pct == 6.0
    assert saved.leverage == 2


def test_invalid_leverage_rejected(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    before = cfg_path.read_text(encoding="utf-8")
    page = client.get("/risk")
    token = _csrf(page.text)
    for bad in (0, 99):
        r = client.post(
            "/risk",
            data=_base_form(token, leverage=bad),
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert "error=risk_invalid" in r.headers["location"]
    assert cfg_path.read_text(encoding="utf-8") == before


def test_cross_margin_requires_confirm(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    page = client.get("/risk")
    token = _csrf(page.text)
    r = client.post(
        "/risk",
        data=_base_form(token, margin_mode="cross"),
        follow_redirects=False,
    )
    assert "error=risk_confirm" in r.headers["location"]
    r2 = client.post(
        "/risk",
        data={**_base_form(token, margin_mode="cross"), "confirm_risky": "1"},
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert load_config(cfg_path).margin_mode == "cross"


@patch("signalpilot.gui.routes.BotController")
def test_running_trader_reload(mock_cls: MagicMock, client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    arm = gui_root / "data" / "live_start_armed"
    arm.write_text("armed\n", encoding="utf-8")
    inst = mock_cls.return_value
    inst.reload_running_trader.return_value = "reloaded"
    page = client.get("/risk")
    token = _csrf(page.text)
    r = client.post("/risk", data=_base_form(token), follow_redirects=False)
    assert r.status_code == 303
    assert "flash=risk_saved_reloaded" in r.headers["location"]
    inst.reload_running_trader.assert_called_once()
    assert arm.is_file()


@patch("signalpilot.gui.routes.BotController")
def test_stopped_trader_no_start(mock_cls: MagicMock, client: TestClient, gui_root: Path) -> None:
    _write_risk_config(gui_root / "configs" / "local.yaml")
    inst = mock_cls.return_value
    inst.reload_running_trader.return_value = "idle"
    page = client.get("/risk")
    token = _csrf(page.text)
    r = client.post("/risk", data=_base_form(token), follow_redirects=False)
    assert "flash=risk_saved_worker_stopped" in r.headers["location"]
    inst.reload_running_trader.assert_called_once()


def test_get_risk_not_json_405(client: TestClient) -> None:
    r = client.get("/risk")
    assert r.status_code == 200
    assert r.status_code != 405


def test_example_yaml_packaged_defaults() -> None:
    example = Path(__file__).resolve().parents[1] / "configs" / "example.yaml"
    raw = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert raw.get("leverage") == 1
    assert raw.get("mode") == "paper"
    assert raw.get("signals", {}).get("follow_api") is False


def test_risk_settings_are_risky_unit() -> None:
    cfg = default_config()
    assert not risk_settings_are_risky(
        cfg,
        leverage=1,
        margin_mode="isolated",
        risk_pct=0.5,
        max_portfolio_risk_pct=2.0,
        daily_loss_limit_pct=3.0,
        weekly_loss_limit_pct=5.0,
        max_drawdown_pct=8.0,
    )
    assert risk_settings_are_risky(
        cfg,
        leverage=5,
        margin_mode="isolated",
        risk_pct=0.5,
        max_portfolio_risk_pct=2.0,
        daily_loss_limit_pct=3.0,
        weekly_loss_limit_pct=5.0,
        max_drawdown_pct=8.0,
    )


def test_apply_risk_form_merges() -> None:
    cfg = default_config()
    out = apply_risk_form(
        cfg,
        leverage=3,
        margin_mode="isolated",
        risk_pct=0.5,
        max_concurrent_positions=10,
        max_positions_per_symbol=1,
        max_portfolio_risk_pct=2.0,
        daily_loss_limit_pct=3.0,
        weekly_loss_limit_pct=5.0,
        max_drawdown_pct=8.0,
        flatten_on_kill=True,
        on_daily_limit="flatten",
    )
    assert out.leverage == 3
    assert out.sizing.mode == "risk_pct"
    assert out.risk.flatten_on_kill is True
    assert out.risk.on_daily_limit == "flatten"
    assert out.mode == cfg.mode


def test_percent_cap_above_100_rejected(client: TestClient, gui_root: Path) -> None:
    cfg_path = gui_root / "configs" / "local.yaml"
    _write_risk_config(cfg_path)
    before = cfg_path.read_text(encoding="utf-8")
    page = client.get("/risk")
    token = _csrf(page.text)
    r = client.post(
        "/risk",
        data={**_base_form(token, max_portfolio_risk_pct=150), "confirm_risky": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=risk_invalid" in r.headers["location"]
    assert cfg_path.read_text(encoding="utf-8") == before


def test_reload_running_trader_helper(gui_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from signalpilot.gui.botctl import BotController

    ctl = BotController(gui_root / "data")
    arm = gui_root / "data" / "live_start_armed"
    arm.write_text("armed\n", encoding="utf-8")
    state = {"running": True}

    def status() -> BotStatus:
        return BotStatus(running=state["running"], pid=1 if state["running"] else None)

    def stop(*, timeout: float = 8.0) -> BotStatus:  # noqa: ARG001
        state["running"] = False
        return BotStatus(running=False)

    def start(config_path, *, mode, cwd=None) -> BotStatus:  # noqa: ARG001
        state["running"] = True
        return BotStatus(running=True, pid=2)

    monkeypatch.setattr(ctl, "status", status)
    monkeypatch.setattr(ctl, "stop", stop)
    monkeypatch.setattr(ctl, "start", start)

    assert (
        ctl.reload_running_trader(gui_root / "configs" / "local.yaml", mode=Mode.live) == "reloaded"
    )
    assert arm.is_file()

    state["running"] = False
    assert ctl.reload_running_trader(gui_root / "configs" / "local.yaml", mode=Mode.live) == "idle"
    assert arm.is_file()
