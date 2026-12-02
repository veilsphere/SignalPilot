"""Display formatting + UI helpers added in the 2026-12 panel redesign."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.ui_format import fmt_num, fmt_signed
from tests.gui_login_helpers import ensure_gui_password_and_login


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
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
    with TestClient(app) as c:
        ensure_gui_password_and_login(c, tmp_path / "data")
        yield c


def test_fmt_num_kills_scientific_notation_and_float_noise() -> None:
    assert fmt_num(3.4710000000000003e-06) == "0.000003471"
    assert fmt_num("3.17e-06") == "0.00000317"
    assert fmt_num(0.1 + 0.2) == "0.3"
    assert fmt_num(520000.0) == "520000"
    assert fmt_num(520000.0, group=True) == "520,000"
    assert fmt_num(1.53130617) == "1.53130617"  # real price precision kept


def test_fmt_num_passthrough_for_non_numbers() -> None:
    assert fmt_num(None) == ""
    assert fmt_num("—") == "—"
    assert fmt_num("abc") == "abc"
    assert fmt_num(0) == "0"


def test_fmt_signed() -> None:
    assert fmt_signed(1.5) == "+1.5"
    assert fmt_signed(-2) == "-2"
    assert fmt_signed(0) == "0"


def test_ui_css_is_served_and_linked(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    assert "/static/ui.css?v=" in page.text
    css = client.get("/static/ui.css")
    assert css.status_code == 200
    assert "sp-responsive-table" in css.text
    assert "http://" not in css.text and "https://" not in css.text  # offline only


def test_dangerous_controls_ask_for_confirmation(client: TestClient) -> None:
    html = client.get("/system/health").text
    assert 'action="/control/stop" data-confirm=' in html
    assert 'class="kill-form"' in html
