"""Dashboard symbol denylist: auth, CSRF, add/remove persistence."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from signalpilot.config import load_config
from signalpilot.gui.app import create_app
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
    assert marker in html
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


def test_filters_and_home_show_denylist_editor(client: TestClient) -> None:
    filters = client.get("/filters")
    assert filters.status_code == 200
    assert 'id="symbol-deny"' in filters.text
    assert "/filters/symbol-deny/add" in filters.text
    # The simple account dashboard also mounts the same editor (rendered after
    # setup). The template is asserted here so this test does not wait on
    # _status_payload exchange/systemd probes used by GET /.
    account = (
        Path(__file__).resolve().parents[1]
        / "signalpilot"
        / "gui"
        / "templates"
        / "simple_account.html"
    )
    assert 'partials/symbol_deny.html' in account.read_text(encoding="utf-8")


def test_add_and_remove_persist_in_local_yaml(client: TestClient, gui_root: Path) -> None:
    token = _csrf(client.get("/filters").text)
    added = client.post(
        "/filters/symbol-deny/add",
        data={
            "csrf_token": token,
            "symbols": "btcusdt, ETH-USDT",
            "next": "/filters",
        },
        follow_redirects=False,
    )
    assert added.status_code == 303
    assert "flash=saved" in added.headers["location"]

    path = gui_root / "configs" / "local.yaml"
    assert path.is_file()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["signals"]["symbol_deny"] == ["BTC/USDT", "ETH/USDT"]
    cfg = load_config(path)
    assert cfg.signals.symbol_deny == ["BTC/USDT", "ETH/USDT"]

    page = client.get("/filters")
    assert "BTC/USDT" in page.text
    assert "ETH/USDT" in page.text

    token = _csrf(page.text)
    removed = client.post(
        "/filters/symbol-deny/remove",
        data={"csrf_token": token, "symbol": "BTC/USDT", "next": "/filters"},
        follow_redirects=False,
    )
    assert removed.status_code == 303
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["signals"]["symbol_deny"] == ["ETH/USDT"]

    # Saving other filters must not wipe the denylist (hidden field).
    token = _csrf(client.get("/filters").text)
    saved = client.post(
        "/filters",
        data={
            "csrf_token": token,
            "strategy_ids": "",
            "symbol_allow": "",
            "symbol_deny": "ETH/USDT",
            "side_long": "1",
            "side_short": "1",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["signals"]["symbol_deny"] == ["ETH/USDT"]


def test_add_requires_login(gui_root: Path) -> None:
    app = create_app(
        host="0.0.0.0",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    with TestClient(app, base_url="http://203.0.113.9:8765") as anon:
        out = anon.post(
            "/filters/symbol-deny/add",
            data={"csrf_token": "x", "symbols": "BTC/USDT"},
            follow_redirects=False,
        )
        assert out.status_code == 303
        assert "/login" in out.headers["location"]
        assert not (gui_root / "configs" / "local.yaml").is_file()


def test_add_rejects_bad_csrf(client: TestClient, gui_root: Path) -> None:
    out = client.post(
        "/filters/symbol-deny/add",
        data={"csrf_token": "bogus", "symbols": "BTC/USDT", "next": "/filters"},
        follow_redirects=False,
    )
    assert out.status_code == 303
    assert "error=csrf" in out.headers["location"]
    path = gui_root / "configs" / "local.yaml"
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        assert raw.get("signals", {}).get("symbol_deny", []) == []


def test_get_on_add_redirects(client: TestClient) -> None:
    out = client.get("/filters/symbol-deny/add", follow_redirects=False)
    assert out.status_code == 303
    assert out.headers["location"] in ("/filters", "/filters/")
