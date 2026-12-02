"""Security regressions from the heavy bug hunt: redirects and analytics paths."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.storage import db as storage
from tests.gui_login_helpers import ensure_gui_password_and_login


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture
def fresh_client(gui_root: Path) -> Iterator[TestClient]:
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
    )
    with TestClient(app) as client:
        yield client


def test_lang_and_theme_reject_protocol_relative_referer(fresh_client: TestClient) -> None:
    for path in ("/lang/fa", "/theme/light"):
        r = fresh_client.get(
            path, headers={"Referer": "//evil.example/phish"}, follow_redirects=False
        )
        assert r.status_code == 303, path
        location = r.headers["location"]
        assert location == "/"
        assert "evil.example" not in location

        r = fresh_client.get(
            path,
            headers={"Referer": "https://evil.example//phish.example/login"},
            follow_redirects=False,
        )
        assert r.status_code == 303, path
        location = r.headers["location"]
        assert not location.startswith("//")
        assert "phish.example" not in location
        assert "evil.example" not in location
        assert location == "/"

        r = fresh_client.get(
            path,
            headers={"Referer": "http://testserver/system/signals"},
            follow_redirects=False,
        )
        assert r.status_code == 303, path
        assert r.headers["location"] == "/system/signals"


def test_analytics_ignores_client_supplied_db_path(gui_root: Path) -> None:
    decoy = gui_root / "decoy.db"
    decoy_conn = sqlite3.connect(str(decoy))
    decoy_conn.execute("CREATE TABLE marker (id INTEGER)")
    decoy_conn.commit()
    decoy_conn.close()
    before = decoy.read_bytes()

    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
    )
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        r = client.get(f"/api/analytics/summary?db_path={decoy}")
        assert r.status_code == 200
        body = r.json()
        assert "orders_by_status" in body
        assert decoy.read_bytes() == before
        app_db = gui_root / "data" / "signalpilot.db"
        assert app_db.is_file()
        conn = storage.connect(app_db)
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        conn.close()
        assert "orders" in tables


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores chmod; cannot make dir unwritable")
def test_setup_save_unwritable_config_redirects(gui_root: Path) -> None:
    from tests.gui_login_helpers import csrf_from_html

    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
    )
    cfg_dir = gui_root / "configs"
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        page = client.get("/setup")
        token = csrf_from_html(page.text)
        cfg_dir.chmod(0o555)
        try:
            r = client.post(
                "/setup",
                data={
                    "csrf_token": token,
                    "exchange": "lbank",
                    "market_type": "spot",
                },
                follow_redirects=False,
            )
            assert r.status_code == 303
            assert r.headers["location"] == "/setup?error=config_write"
            shown = client.get("/setup?error=config_write")
            assert shown.status_code == 200
            assert "Could not save settings" in shown.text
            assert "Internal Server Error" not in shown.text
        finally:
            cfg_dir.chmod(0o755)

