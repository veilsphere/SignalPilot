"""Light-theme tokens stay complete and are not overridden by dark shell rules."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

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


LIGHT_TOKENS = (
    "--sp-bg:",
    "--sp-text:",
    "--sp-green:",
    "--control-bg:",
    "--hero-bg:",
    "--hero-fg:",
    "--sidebar-bg:",
    "--table-head-bg:",
    "--input-bg:",
    "--tool-pill-bg:",
    "--pro-hero-bg:",
    "--metric-bg:",
    "--alert-info-bg:",
)


def test_css_defines_light_and_dark_surface_tokens(client: TestClient) -> None:
    css = client.get("/static/style.css")
    assert css.status_code == 200
    text = css.text
    light_idx = text.index('[data-theme="light"]')
    dark_idx = text.index('[data-theme="dark"] {')
    assert light_idx < dark_idx
    light_block = text[light_idx:dark_idx]
    dark_block = text[dark_idx:]
    for token in LIGHT_TOKENS:
        assert token in light_block, token
        assert token in dark_block, token
    assert "background: var(--control-bg)" in text
    assert "var(--sp-bg)" in text
    assert "var(--hero-bg)" in text
    assert "var(--pro-hero-bg)" in text
    assert (
        "radial-gradient(ellipse at 45% 0, var(--shell-glow), transparent 60%), var(--sp-bg)"
        in text
    )
    # Dark alert styling must not be forced onto the pro/simple shells in light mode.
    assert ".sp-pro-shell .alert" not in text
    assert ".sp-simple-shell .alert" not in text


def test_light_wordmark_is_served_and_referenced(client: TestClient) -> None:
    asset = client.get("/static/brand/logo-wordmark-light.png")
    assert asset.status_code == 200
    assert asset.headers.get("content-type", "").startswith("image/")
    assert len(asset.content) > 1000
    client.get("/theme/light", follow_redirects=False)
    page = client.get("/")
    assert 'data-theme="light"' in page.text
    assert "/static/brand/logo-wordmark-light.png" in page.text
    assert "/static/brand/logo-wordmark.png" in page.text
    login = client.get("/login")
    assert "/static/brand/logo-wordmark-light.png" in login.text
