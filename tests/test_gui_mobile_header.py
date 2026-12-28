"""Mobile header: hamburger drawer and fit-to-phone layout markers."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.i18n import t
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


def test_dashboard_has_mobile_nav_controls(gui_client: TestClient) -> None:
    r = gui_client.get("/")
    assert r.status_code == 200
    html = r.text
    assert "/static/style.css?v=" in html
    assert "/static/app.js?v=" in html
    assert 'id="sp-sidebar"' in html
    assert 'class="sp-nav-toggle"' in html or 'id="sp-nav-toggle"' in html
    assert 'aria-controls="sp-sidebar"' in html
    assert 'aria-expanded="false"' in html
    assert 'id="sp-nav-backdrop"' in html
    assert "sp-nav-backdrop" in html
    assert "sp-nav-drawer-close" in html
    assert t("nav_open_menu", "en") in html
    assert t("nav_close_menu", "en") in html


def test_mobile_nav_css_and_js_assets() -> None:
    root = Path(__file__).resolve().parents[1]
    css = (root / "signalpilot/gui/static/style.css").read_text(encoding="utf-8")
    js = (root / "signalpilot/gui/static/app.js").read_text(encoding="utf-8")
    assert "body.sp-nav-open" in css
    assert "overflow-x: hidden" in css
    assert "inset-inline-start: -110%" in css
    assert ".sidebar.sp-sidebar.is-open" in css
    assert "overflow-x: clip" not in css.split("@media (max-width: 900px)")[1].split("@media")[0]
    assert "sp-nav-toggle" in css
    assert "function initNavDrawer" in js
    assert 'sidebar.classList.add("is-open")' in js
    open_idx = js.index("function openDrawer")
    open_block = js[open_idx : js.index("if (isMobile())", open_idx)]
    assert "if (!isMobile()) return" not in open_block


def test_persian_mobile_nav_labels(gui_client: TestClient) -> None:
    gui_client.cookies.set("lang", "fa")
    r = gui_client.get("/")
    assert r.status_code == 200
    assert t("nav_open_menu", "fa") in r.text
    assert t("nav_close_menu", "fa") in r.text
