"""Shared helpers for authenticated GUI TestClient sessions."""

from __future__ import annotations

from fastapi.testclient import TestClient

from signalpilot.gui.auth import set_password


def csrf_from_html(html: str) -> str:
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


def first_run_set_password(client: TestClient, password: str = "correct-horse") -> None:
    login = client.get("/login")
    assert login.status_code == 200
    token = csrf_from_html(login.text)
    r = client.post(
        "/login",
        data={
            "csrf_token": token,
            "username": "admin",
            "new_password": password,
            "confirm_password": password,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303


def login_as_admin(client: TestClient, password: str = "correct-horse") -> None:
    page = client.get("/login")
    token = csrf_from_html(page.text)
    r = client.post(
        "/login",
        data={
            "csrf_token": token,
            "username": "admin",
            "password": password,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303


def ensure_gui_password_and_login(
    client: TestClient, data_dir, password: str = "testpass123456"
) -> None:
    set_password(data_dir, password)
    login_as_admin(client, password)
