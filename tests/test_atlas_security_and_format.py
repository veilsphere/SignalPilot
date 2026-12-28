"""Regression tests for A06 (/lang hardening), A07 (CSP & inline JS), and A10 (fmt_num)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from signalpilot.gui.auth import set_password
from signalpilot.gui.http_security import build_security_headers
from signalpilot.gui.ui_format import fmt_num, fmt_signed
from signalpilot.notify.telegram_lang import lang_store_path


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None, "csrf_token missing from HTML"
    return m.group(1)


@pytest.mark.parametrize(
    ("raw", "expected_nonempty"),
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("NaN", True),
        ("Infinity", True),
        ("-Infinity", True),
        (float("nan"), True),
        (float("inf"), True),
        (float("-inf"), True),
        ("1e100", True),
        ("-1e100", True),
        ("1e-30", True),
        ("-1e-30", True),
        ("1e308", True),
        ("not-a-number", True),
        (0, True),
        ("-0.0", True),
        (-123.456, True),
        (3.4710000000000003e-06, True),
    ],
)
def test_a10_fmt_num_never_raises(raw: object, expected_nonempty: bool) -> None:
    out = fmt_num(raw)
    assert isinstance(out, str)
    assert bool(out) is expected_nonempty
    assert isinstance(fmt_signed(raw), str)


def test_a10_fmt_num_formatting_accuracy() -> None:
    assert fmt_num("1e100") == "1.000000e+100"
    assert fmt_num("-1e100") == "-1.000000e+100"
    assert fmt_num("1e-30") == "1.000000e-30"
    assert fmt_num(520000.0, group=True) == "520,000"
    assert fmt_num(3.4710000000000003e-06) == "0.000003471"
    assert fmt_num("-0.0") == "0"
    assert fmt_signed("1e100") == "+1.000000e+100"
    assert fmt_signed("-1e100") == "-1.000000e+100"
    assert fmt_signed("NaN") == "NaN"
    assert fmt_signed("Infinity") == "Infinity"


def _make_auth_app(tmp_path: Path) -> TestClient:
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "local.yaml").write_text(
        "mode: paper\nnotifications:\n  telegram_chat_ids: [111222]\n",
        encoding="utf-8",
    )
    set_password(data, "strong-pass-123")
    app = create_app(
        host="127.0.0.1",
        root=tmp_path,
        config_path=cfg_dir / "local.yaml",
        env_path=tmp_path / ".env",
        data_dir=data,
    )
    return TestClient(app)


def test_a06_guest_lang_sets_cookie_only_and_blocks_server_mutation(tmp_path: Path) -> None:
    with _make_auth_app(tmp_path) as guest:
        r = guest.get("/lang/fa", follow_redirects=False)
        assert r.status_code == 303
        assert r.cookies.get("lang") == "fa"
        assert not lang_store_path(tmp_path / "data").exists()
        r_post = guest.post("/lang/fa", data={"csrf_token": "fake"}, follow_redirects=False)
        assert r_post.status_code == 303
        assert r_post.headers["location"].startswith("/login")
        assert not lang_store_path(tmp_path / "data").exists()


def test_a06_lang_open_redirect_blocked(tmp_path: Path) -> None:
    with _make_auth_app(tmp_path) as guest:
        for bad_ref in [
            "https://evil.example/steal",
            "//evil.example/steal",
            "/\\evil.example",
            "javascript:alert(1)",
        ]:
            r = guest.get("/lang/de", headers={"Referer": bad_ref}, follow_redirects=False)
            assert r.status_code == 303
            assert r.headers["location"] == "/"


def test_a06_authenticated_post_requires_valid_csrf_and_persists(tmp_path: Path) -> None:
    with _make_auth_app(tmp_path) as client:
        login_page = client.get("/login")
        token = _csrf(login_page.text)
        r_login = client.post(
            "/login",
            data={"csrf_token": token, "username": "admin", "password": "strong-pass-123"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303
        r_bad = client.post("/lang/de", data={"csrf_token": "wrong"}, follow_redirects=False)
        assert r_bad.status_code == 403
        assert not lang_store_path(tmp_path / "data").exists()
        home = client.get("/")
        valid_csrf = _csrf(home.text)
        r_ok = client.post("/lang/de", data={"csrf_token": valid_csrf}, follow_redirects=False)
        assert r_ok.status_code == 303
        assert r_ok.cookies.get("lang") == "de"
        store = json.loads(lang_store_path(tmp_path / "data").read_text(encoding="utf-8"))
        assert store.get("default") == "de"
        assert store.get("111222") == "de"


def test_a07_csp_disallows_unsafe_inline_and_eval_scripts() -> None:
    headers = build_security_headers()
    csp = headers["Content-Security-Policy"]
    assert "object-src 'none'" in csp
    assert "'unsafe-eval'" not in csp
    m = re.search(r"script-src\s+([^;]+)", csp)
    assert m is not None
    assert "'unsafe-inline'" not in m.group(1)


def test_a07_templates_have_no_inline_script_or_on_handlers() -> None:
    tpl_root = Path("signalpilot/gui/templates")
    for html_file in tpl_root.rglob("*.html"):
        txt = html_file.read_text(encoding="utf-8")
        assert "<script>" not in txt.lower(), f"Inline <script> in {html_file}"
        assert not re.search(r"\son(click|change|submit|input|load)=", txt, re.I), (
            f"Inline event handler in {html_file}"
        )
