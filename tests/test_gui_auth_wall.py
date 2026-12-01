"""Dashboard login wall — first-run password, middleware allowlist, rate limit."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.routes import POST_ONLY_FORM_TARGETS
from starlette.requests import Request

from signalpilot.gui.auth import (
    _login_failures,
    auth_store_path,
    is_login_locked,
    load_login_failures,
    record_login_failure,
    set_password,
)
from signalpilot.gui.http_security import (
    build_security_headers,
    client_ip_from_request,
    session_cookie_secure,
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


def test_get_logout_redirects_instead_of_405_json(gui_root: Path) -> None:
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        for path in ("/logout", "/logout?error=csrf"):
            r = client.get(path, follow_redirects=False)
            assert r.status_code == 303, path
            assert r.headers["location"].startswith("/login"), path
            body = r.text or ""
            assert "Method Not Allowed" not in body
            ctype = r.headers.get("content-type", "")
            assert "application/json" not in ctype
        # GET must not clear the session (that would be a CSRF logout).
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200


def test_logout_csrf_failure_redirects_to_login(gui_root: Path) -> None:
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        r = client.post("/logout", data={"csrf_token": "bogus"}, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login?error=csrf"
        # Session remains until a valid POST.
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200


def test_header_ticker_partial_does_not_invalidate_logout_csrf(gui_root: Path) -> None:
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        home = client.get("/")
        token = csrf_from_html(home.text)
        tickers = client.get("/partials/tickers")
        assert tickers.status_code == 200
        out = client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
        assert out.status_code == 303
        assert out.headers["location"] == "/login"
        denied = client.get("/", follow_redirects=False)
        assert denied.status_code == 303


def _assert_not_json_405(response, path: str) -> None:
    assert response.status_code != 405, path
    body = response.text or ""
    assert "Method Not Allowed" not in body
    assert "application/json" not in response.headers.get("content-type", "")
    assert response.status_code == 303, path


def test_get_post_only_forms_redirect_instead_of_405_json(gui_root: Path) -> None:
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        assert "/simple/start" in POST_ONLY_FORM_TARGETS
        for action, target in POST_ONLY_FORM_TARGETS.items():
            for path in (action, f"{action}?error=csrf"):
                r = client.get(path, follow_redirects=False)
                _assert_not_json_405(r, path)
                location = r.headers["location"]
                assert location.startswith(target), (path, location)
                if path.endswith("error=csrf"):
                    assert "error=csrf" in location
        # The simple-start case Ali hit on the server.
        r = client.get("/simple/start?error=csrf", follow_redirects=False)
        _assert_not_json_405(r, "/simple/start?error=csrf")
        assert r.headers["location"] == "/?error=csrf"
        # Session is unchanged by these GETs.
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200


def test_simple_start_csrf_failure_redirects_to_dashboard(gui_root: Path) -> None:
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        r = client.post(
            "/simple/start",
            data={"csrf_token": "bogus", "preset_id": "paper_balanced"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/?error=csrf"
        assert r.headers["location"] != "/simple/start?error=csrf"


def test_ticker_partial_does_not_invalidate_simple_start_csrf(gui_root: Path) -> None:
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        home = client.get("/")
        token = csrf_from_html(home.text)
        assert client.get("/partials/tickers").status_code == 200
        # Empty preset fails after CSRF, proving the reused token was accepted.
        r = client.post(
            "/simple/start",
            data={"csrf_token": token, "preset_id": ""},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert r.headers["location"] == "/?error=preset"


def test_valid_csrf_post_on_plain_http_public_host(gui_root: Path) -> None:
    app = create_app(host="0.0.0.0", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app, base_url="http://203.0.113.9:8765") as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        home = client.get("/")
        assert home.status_code == 200
        for header in home.headers.get_list("set-cookie"):
            if header.lower().startswith("session="):
                assert "secure" not in header.lower()
        token = csrf_from_html(home.text)
        assert client.get("/partials/tickers").status_code == 200
        out = client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
        assert out.status_code == 303
        assert out.headers["location"] == "/login"
        denied = client.get("/", follow_redirects=False)
        assert denied.status_code == 303
        assert "/login" in denied.headers["location"]


def test_logout_control_lives_in_header_not_sidebar(gui_root: Path) -> None:
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=gui_root / "data")
    with TestClient(app) as client:
        ensure_gui_password_and_login(client, gui_root / "data")
        for path in ("/", "/view/simple", "/view/pro"):
            page = client.get(path, follow_redirects=True)
            assert page.status_code == 200
            html = page.text
            assert 'class="sp-header-logout"' in html
            assert 'action="/logout"' in html
            assert 'class="sp-header-theme"' in html
            assert 'href="/theme/light"' in html
            assert 'href="/theme/dark"' in html
            assert "sp-lang-top" in html
            assert "side-logout" not in html
            assert "side-footer" not in html
            assert "sp-sidebar-tools" not in html
            assert "sp-lang-pill" not in html
            form_start = html.find('class="sp-header-logout"')
            assert form_start != -1
            form = html[max(0, form_start - 80) : html.find("</form>", form_start) + 7]
            assert "method=" in form.lower() and "post" in form.lower()
            assert 'name="csrf_token"' in form
            assert 'action="/logout"' in form
            token = csrf_from_html(form)
            assert token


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


def _fake_request(
    *,
    client_host: str = "203.0.113.9",
    scheme: str = "http",
    headers: dict[str, str] | None = None,
) -> Request:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": "/login",
        "raw_path": b"/login",
        "query_string": b"",
        "headers": hdrs,
        "client": (client_host, 50000),
        "server": ("testserver", 80),
    }
    return Request(scope)


def test_client_ip_ignores_spoofed_forwarded_by_default() -> None:
    req = _fake_request(headers={"x-forwarded-for": "8.8.8.8"})
    assert client_ip_from_request(req) == "203.0.113.9"


def test_client_ip_honors_forwarded_from_trusted_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIGNALPILOT_GUI_TRUSTED_PROXIES", "203.0.113.9")
    req = _fake_request(headers={"x-forwarded-for": "198.51.100.22, 203.0.113.9"})
    assert client_ip_from_request(req) == "198.51.100.22"


def test_session_cookie_not_secure_on_loopback_http() -> None:
    req = _fake_request(client_host="127.0.0.1", scheme="http")
    assert not session_cookie_secure(req)


def test_session_cookie_not_secure_on_public_http() -> None:
    req = _fake_request(client_host="203.0.113.9", scheme="http")
    assert not session_cookie_secure(req)


def test_session_cookie_not_secure_on_public_http_even_if_https_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIGNALPILOT_GUI_HTTPS", "1")
    req = _fake_request(client_host="203.0.113.9", scheme="http")
    assert not session_cookie_secure(req)


def test_session_cookie_secure_on_https() -> None:
    req = _fake_request(client_host="203.0.113.9", scheme="https")
    assert session_cookie_secure(req)


def test_session_cookie_secure_behind_trusted_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIGNALPILOT_GUI_TRUSTED_PROXIES", "127.0.0.1")
    req = _fake_request(
        client_host="127.0.0.1",
        scheme="http",
        headers={"x-forwarded-proto": "https"},
    )
    assert session_cookie_secure(req)


def test_login_page_without_sidebar_chrome(fresh_client: TestClient) -> None:
    html = fresh_client.get("/login").text
    assert "sp-side-nav" not in html
    assert "side-nav" not in html
    assert 'href="/system/health"' not in html


def test_security_headers_on_public_route(fresh_client: TestClient) -> None:
    r = fresh_client.get("/healthz")
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"
    assert "default-src 'self'" in (r.headers.get("content-security-policy") or "")


def test_build_security_headers_nonempty() -> None:
    assert "Content-Security-Policy" in build_security_headers()


def test_login_rate_limit_persists_across_reload(gui_root: Path) -> None:
    _login_failures.clear()
    data = gui_root / "data"
    set_password(data, "persist-pass123")
    app = create_app(host="127.0.0.1", root=gui_root, data_dir=data)
    with TestClient(app) as client:
        for _ in range(5):
            page = client.get("/login")
            token = csrf_from_html(page.text)
            client.post(
                "/login",
                data={"csrf_token": token, "username": "admin", "password": "bad"},
                follow_redirects=False,
            )
    assert is_login_locked("testclient")
    _login_failures.clear()
    load_login_failures(data)
    assert is_login_locked("testclient")


def test_loopback_login_sets_session_without_secure_flag(fresh_client: TestClient) -> None:
    login = fresh_client.get("/login")
    token = csrf_from_html(login.text)
    r = fresh_client.post(
        "/login",
        data={
            "csrf_token": token,
            "username": "admin",
            "new_password": "local-only-99",
            "confirm_password": "local-only-99",
        },
        follow_redirects=False,
    )
    cookies = r.headers.get_list("set-cookie")
    session = next((c for c in cookies if c.lower().startswith("session=")), "")
    assert session
    assert "secure" not in session.lower()


def test_gui_bind_defaults_to_loopback() -> None:
    import inspect

    from signalpilot.gui.app import create_app, run_gui

    assert inspect.signature(create_app).parameters["host"].default == "127.0.0.1"
    assert inspect.signature(run_gui).parameters["host"].default == "127.0.0.1"
