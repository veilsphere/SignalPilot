"""GUI self-update check helpers and routes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot import __version__
from signalpilot.gui.app import create_app
from signalpilot.gui.updates import (
    DEPLOY_COMMIT_FILE,
    UPDATE_APPLY_PHRASE,
    UpdateStatus,
    check_for_updates,
    resolve_git_root,
    working_tree_dirty,
)
from signalpilot.gui.i18n import t
from tests.gui_login_helpers import csrf_from_html, ensure_gui_password_and_login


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


def test_git_work_tree_reports_branch_and_commit(git_roots: tuple[Path, Path]) -> None:
    work, _remote = git_roots
    assert resolve_git_root(work) is not None
    snap = check_for_updates(work, app_version=__version__, do_fetch=False)
    assert snap.status != UpdateStatus.not_a_git_checkout
    assert snap.branch == "main"
    assert snap.local_commit not in ("unknown", "—", "")
    assert snap.local_commit != "HEAD"


def test_non_git_root_honest_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_root = tmp_path / "install"
    app_root.mkdir()
    monkeypatch.setattr(
        "signalpilot.gui.updates._editable_install_repo_root",
        lambda: None,
    )
    snap = check_for_updates(app_root, app_version=__version__, do_fetch=False)
    assert snap.status == UpdateStatus.not_a_git_checkout
    assert snap.branch == "—"
    assert snap.local_commit == "—"
    assert snap.message_key == "updates_status_not_a_git_checkout"


def test_deploy_commit_shown_without_git(tmp_path: Path) -> None:
    app_root = tmp_path / "install"
    app_root.mkdir()
    (app_root / DEPLOY_COMMIT_FILE).write_text("deadbeefcafebabe\n", encoding="utf-8")
    snap = check_for_updates(app_root, app_version=__version__, do_fetch=False)
    assert snap.status == UpdateStatus.deployed_install
    assert snap.local_commit == "deadbeefcafe"
    assert snap.message_key == "updates_status_deployed_install"


def test_dev_checkout_resolves_real_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """App root may be a data dir while the package lives in a real git checkout."""
    repo_root = Path(__file__).resolve().parents[1]
    if resolve_git_root(repo_root) is None:
        pytest.skip("SignalPilot checkout is not available as a git work tree")
    app_root = tmp_path / "runtime"
    app_root.mkdir()
    snap = check_for_updates(app_root, app_version=__version__, do_fetch=False)
    assert snap.status not in (
        UpdateStatus.not_a_git_checkout,
        UpdateStatus.deployed_install,
    )  # no_upstream is fine: a fresh local branch still proves git was resolved
    assert snap.branch not in ("HEAD", "—", "")
    assert snap.local_commit not in ("unknown", "—", "")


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


def test_system_updates_page_200(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.get("/system/updates")
    assert r.status_code == 200
    assert "pro-updates" in r.text
    assert t("panel_heading_updates", "en") in r.text
    assert 'id="sp-updates"' in r.text


def test_pro_nav_links_to_updates(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.get("/system/updates")
    assert 'href="/system/updates"' in r.text
    assert t("nav_updates", "en") in r.text


def test_overview_no_updates_embed(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.get("/")
    assert r.status_code == 200
    assert "sp-updates-root" not in r.text
    assert 'id="sp-updates"' not in r.text


def test_setup_no_updates_embed(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.get("/setup")
    assert r.status_code == 200
    assert "sp-updates-root" not in r.text
    assert 'id="sp-updates"' not in r.text


def test_fa_updates_page_strings_are_translated() -> None:
    keys = (
        "nav_updates",
        "panel_heading_updates",
        "intro_updates",
        "pro_help_updates",
        "updates_status_not_a_git_checkout",
        "updates_status_deployed_install",
    )
    leftover = ("fast-forward", "origin", "checkout", "deploy", "Check", "Apply")
    for key in keys:
        fa = t(key, "fa")
        en = t(key, "en")
        assert fa and fa != en, key
        lower = fa.lower()
        for token in leftover:
            assert token.lower() not in lower, f"{key} still contains {token!r}: {fa}"


def test_updates_partial_route_200(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.get("/partials/updates")
    assert r.status_code == 200
    assert "pro-updates" in r.text
    assert t("updates_section_title", "en") in r.text


def test_updates_post_csrf_get_redirects(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    for path in ("/system/updates/check", "/system/updates/apply"):
        r = gui_client.get(path, follow_redirects=False)
        assert r.status_code == 303, path
        assert r.headers["location"] == "/system/updates"
        assert "application/json" not in (r.headers.get("content-type") or "")
        r = gui_client.get(f"{path}?error=csrf", follow_redirects=False)
        assert r.status_code == 303, path
        assert r.headers["location"] == "/system/updates?error=csrf"


def test_apply_rejects_wrong_phrase(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    page = gui_client.get("/system/updates")
    csrf = csrf_from_html(page.text)
    r = gui_client.post(
        "/system/updates/apply",
        data={"csrf_token": csrf, "confirm": "NOPE"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/system/updates?error=updates_confirm"
    assert UPDATE_APPLY_PHRASE == "APPLY UPDATE"


def test_apply_csrf_failure_redirects_to_updates_page(gui_client: TestClient) -> None:
    gui_client.get("/view/pro", follow_redirects=True)
    r = gui_client.post(
        "/system/updates/apply",
        data={"csrf_token": "bogus", "confirm": UPDATE_APPLY_PHRASE},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/system/updates?error=csrf"