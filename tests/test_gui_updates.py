"""GUI self-update check helpers and routes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot import __version__
from signalpilot.gui.app import create_app
from tests.gui_login_helpers import ensure_gui_password_and_login
from signalpilot.gui.i18n import t
from signalpilot.gui.updates import (
    UPDATE_APPLY_PHRASE,
    UpdateStatus,
    check_for_updates,
    working_tree_dirty,
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def git_roots(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    remote.mkdir()
    _git(tmp_path, "init", "--bare", str(remote))
    work.mkdir()
    _git(work, "init")
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "T")
    readme = work / "README.md"
    readme.write_text("v1\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "v1")
    _git(work, "branch", "-M", "main")
    _git(work, "remote", "add", "origin", str(remote))
    _git(work, "push", "-u", "origin", "main")
    return work, remote


def test_working_tree_dirty_ignores_data_and_env(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "tracked.txt").write_text("ok\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "init")
    assert not working_tree_dirty(repo)
    (repo / "data").mkdir()
    (repo / "data" / "x.db").write_bytes(b"x")
    (repo / ".env").write_text("SECRET=x\n", encoding="utf-8")
    assert not working_tree_dirty(repo)
    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    assert working_tree_dirty(repo)


def test_check_up_to_date(git_roots: tuple[Path, Path]) -> None:
    work, _remote = git_roots
    snap = check_for_updates(work, app_version=__version__, do_fetch=True)
    assert snap.status == UpdateStatus.up_to_date
    assert snap.behind == 0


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


def test_updates_partial_route_200(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.get("/partials/updates")
    assert r.status_code == 200
    assert "pro-updates" in r.text
    assert t("updates_section_title", "en") in r.text


def test_apply_rejects_wrong_phrase(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    home = gui_client.get("/")
    csrf = ""
    for line in home.text.split('name="csrf_token" value="'):
        if len(line) > 10:
            csrf = line.split('"', 1)[0]
            break
    r = gui_client.post(
        "/system/updates/apply",
        data={"csrf_token": csrf, "confirm": "NOPE"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert UPDATE_APPLY_PHRASE == "APPLY UPDATE"