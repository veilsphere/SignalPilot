"""Dashboard login wall — first-run password, middleware allowlist, rate limit."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.auth import (
    _login_failures,
    auth_store_path,
    record_login_failure,
    set_password,
)
from signalpilot.signals.webhook import verify_mtb_signature
from tests.gui_login_helpers import (
    csrf_from_html,
    ensure_gui_password_and_login,
    first_run_set_password,
    login_as_admin,
)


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


def test_first_run_blocks_dashboard(fresh_client: TestClient) -> None:
    r = fresh_client.get("/", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_first_run_sets_password_hash_not_plaintext(
    fresh_client: TestClient, gui_root: Path
) -> None:
    first_run_set_password(fresh_client, "first-run-pass")
    path = auth_store_path(gui_root / "data")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["username"] == "admin"
    assert raw["password_hash"].startswith("scrypt$")
    assert "first-run-pass" not in path.read_text(encoding="utf-8")
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600


def test_wrong_username_generic_error(fresh_client: TestClient, gui_root: Path) -> None:
    set_password(gui_root / "data", "correct-horse")
    login = fresh_client.get("/login")
    token = csrf_from_html(login.text)
    r = fresh_client.post(
        "/login",
        data={"csrf_token": token, "username": "root", "password": "correct-horse"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "error=wrong" in r.headers["location"]


def test_logout_clears_session(gui_root: Path) -> None:
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        home = client.get("/")
        assert home.status_code == 200
        token = csrf_from_html(home.text)
        out = client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
        assert out.status_code == 303
        denied = client.get("/", follow_redirects=False)
        assert denied.status_code == 303
        assert "/login" in denied.headers["location"]


def test_analytics_and_view_require_login(fresh_client: TestClient, gui_root: Path) -> None:
    set_password(gui_root / "data", "correct-horse")
    r1 = fresh_client.get("/view/pro", follow_redirects=False)
    assert r1.status_code == 303
    r2 = fresh_client.get("/api/analytics/summary?db_path=nope.db", follow_redirects=False)
    assert r2.status_code == 303


def test_login_rate_limit(fresh_client: TestClient, gui_root: Path) -> None:
    _login_failures.clear()
    set_password(gui_root / "data", "correct-horse")
    for _ in range(5):
        page = fresh_client.get("/login")
        token = csrf_from_html(page.text)
        fresh_client.post(
            "/login",
            data={"csrf_token": token, "username": "admin", "password": "bad"},
            follow_redirects=False,
        )
    page = fresh_client.get("/login")
    token = csrf_from_html(page.text)
    locked = fresh_client.post(
        "/login",
        data={"csrf_token": token, "username": "admin", "password": "bad"},
        follow_redirects=False,
    )
    assert "error=lockout" in locked.headers["location"]


def test_login_page_brand_assets(fresh_client: TestClient) -> None:
    html = fresh_client.get("/login").text
    assert "/static/brand/logo-wordmark.png" in html
    assert "/static/brand/icon-256.png" in html
    assert 'href="/static/favicon.ico"' in html or "favicon.ico" in html


def test_healthz_without_session(fresh_client: TestClient) -> None:
    assert fresh_client.get("/healthz").json()["status"] == "ok"


def test_webhook_hmac_still_independent() -> None:
    assert not verify_mtb_signature(
        raw_body=b'{"id":"1"}',
        header_value="t=1,v1=deadbeef",
        signing_secret="secret",
    )


def test_loopback_requires_login_after_password(fresh_client: TestClient, gui_root: Path) -> None:
    set_password(gui_root / "data", "loopback-only")
    r = fresh_client.get("/", follow_redirects=False)
    assert r.status_code == 303
    login_as_admin(fresh_client, "loopback-only")
    assert fresh_client.get("/").status_code == 200


def test_record_login_failure_helper() -> None:
    _login_failures.clear()
    ip = "test-ip"
    for _ in range(4):
        record_login_failure(ip)
    assert not _login_failures[ip][1]
    record_login_failure(ip)
    assert _login_failures[ip][1] > 0