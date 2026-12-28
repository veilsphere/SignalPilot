"""Read-only git update checks and explicit fast-forward apply for the GUI."""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

UPDATE_APPLY_PHRASE = "APPLY UPDATE"
DEPLOY_COMMIT_FILE = ".deploy-commit"

_BERLIN = ZoneInfo("Europe/Berlin")

# Operator-local paths that must never block updates or be stashed.
_IGNORE_DIRTY = frozenset(
    {
        ".env",
        "configs/local.yaml",
    }
)
_IGNORE_DIRTY_PREFIXES = ("data/", "graphify-out/")


class UpdateStatus(StrEnum):
    up_to_date = "up_to_date"
    update_available = "update_available"
    fetch_failed = "fetch_failed"
    dirty_tree = "dirty_tree"
    diverged = "diverged"
    non_fast_forward = "non_fast_forward"
    no_upstream = "no_upstream"
    not_a_git_checkout = "not_a_git_checkout"
    deployed_install = "deployed_install"
    apply_failed = "apply_failed"
    apply_ok = "apply_ok"


@dataclass(frozen=True)
class UpdateSnapshot:
    status: UpdateStatus
    branch: str
    local_commit: str
    remote_commit: str | None
    behind: int
    ahead: int
    can_fast_forward: bool
    dirty: bool
    checked_at: str
    message_key: str
    app_version: str

    def checked_at_berlin(self) -> str:
        try:
            dt = datetime.fromisoformat(self.checked_at.replace("Z", "+00:00"))
        except ValueError:
            return self.checked_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(_BERLIN).strftime("%Y-%m-%d %H:%M %Z")


def _git(root: Path, *args: str, timeout: float = 90.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _read_line(proc: subprocess.CompletedProcess[str]) -> str:
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip().splitlines()[0] if proc.stdout.strip() else ""


def _is_inside_work_tree(root: Path) -> bool:
    proc = _git(root, "rev-parse", "--is-inside-work-tree")
    return proc.returncode == 0 and (proc.stdout or "").strip().lower() == "true"


def _walk_app_root_candidates(app_root: Path) -> list[Path]:
    candidates: list[Path] = []
    walked = app_root.resolve()
    for _ in range(12):
        candidates.append(walked)
        if walked.parent == walked:
            break
        walked = walked.parent
    return candidates


def _editable_install_repo_root() -> Path | None:
    """When running from a source checkout, allow git ops if app root is outside the tree."""
    import importlib.util

    repo = Path(__file__).resolve().parent.parent.parent
    if not _is_inside_work_tree(repo):
        return None
    spec = importlib.util.find_spec("signalpilot")
    if not spec or not spec.submodule_search_locations:
        return None
    pkg = Path(spec.submodule_search_locations[0]).resolve()
    try:
        pkg.relative_to(repo)
    except ValueError:
        return None
    return repo


def resolve_git_root(app_root: Path) -> Path | None:
    """Return the nearest confirmed git work tree for update operations."""
    for candidate in _walk_app_root_candidates(app_root):
        if _is_inside_work_tree(candidate):
            return candidate
    if _read_deploy_commit(app_root):
        return None
    fallback = _editable_install_repo_root()
    if fallback is not None:
        return fallback
    return None


def _read_deploy_commit(app_root: Path) -> str | None:
    path = app_root / DEPLOY_COMMIT_FILE
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    return raw.splitlines()[0].strip() or None


def _short_sha(sha: str) -> str:
    if len(sha) > 12:
        return sha[:12]
    return sha


def _local_commit(git_root: Path) -> str:
    proc = _git(git_root, "rev-parse", "--short", "HEAD")
    return _read_line(proc) or "—"


def _current_branch(git_root: Path) -> str:
    proc = _git(git_root, "symbolic-ref", "--short", "HEAD")
    ref = _read_line(proc)
    if ref:
        return ref
    head_proc = _git(git_root, "rev-parse", "--short", "HEAD")
    short = _read_line(head_proc)
    if short:
        return f"detached ({short})"
    return "—"


def _upstream(root: Path) -> str | None:
    proc = _git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    ref = _read_line(proc)
    return ref or None


def _ignored_dirty_path(path: str) -> bool:
    if path in _IGNORE_DIRTY:
        return True
    return any(path.startswith(prefix) for prefix in _IGNORE_DIRTY_PREFIXES)


def working_tree_dirty(root: Path) -> bool:
    proc = _git(root, "status", "--porcelain")
    if proc.returncode != 0:
        return True
    for line in (proc.stdout or "").splitlines():
        if not line.strip():
            continue
        path = line[3:].strip().strip('"')
        if _ignored_dirty_path(path):
            continue
        return True
    return False


def _count(root: Path, rev_range: str) -> int:
    proc = _git(root, "rev-list", "--count", rev_range)
    if proc.returncode != 0:
        return 0
    try:
        return int((proc.stdout or "0").strip() or "0")
    except ValueError:
        return 0


def _can_fast_forward(root: Path, upstream: str) -> bool:
    proc = _git(root, "merge-base", "--is-ancestor", "HEAD", upstream)
    return proc.returncode == 0


def _non_git_snapshot(app_root: Path, *, app_version: str, checked_at: str) -> UpdateSnapshot:
    deploy = _read_deploy_commit(app_root)
    if deploy:
        return UpdateSnapshot(
            status=UpdateStatus.deployed_install,
            branch="—",
            local_commit=_short_sha(deploy),
            remote_commit=None,
            behind=0,
            ahead=0,
            can_fast_forward=False,
            dirty=False,
            checked_at=checked_at,
            message_key="updates_status_deployed_install",
            app_version=app_version,
        )
    return UpdateSnapshot(
        status=UpdateStatus.not_a_git_checkout,
        branch="—",
        local_commit="—",
        remote_commit=None,
        behind=0,
        ahead=0,
        can_fast_forward=False,
        dirty=False,
        checked_at=checked_at,
        message_key="updates_status_not_a_git_checkout",
        app_version=app_version,
    )


def check_for_updates(root: Path, *, app_version: str, do_fetch: bool = True) -> UpdateSnapshot:
    now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    git_root = resolve_git_root(root)
    if git_root is None:
        return _non_git_snapshot(root, app_version=app_version, checked_at=now)

    branch = _current_branch(git_root)
    local = _local_commit(git_root)
    upstream = _upstream(git_root)
    dirty = working_tree_dirty(git_root)

    if upstream is None:
        return UpdateSnapshot(
            status=UpdateStatus.no_upstream,
            branch=branch,
            local_commit=local,
            remote_commit=None,
            behind=0,
            ahead=0,
            can_fast_forward=False,
            dirty=dirty,
            checked_at=now,
            message_key="updates_status_no_upstream",
            app_version=app_version,
        )

    if do_fetch:
        fetch = _git(git_root, "fetch", "origin")
        if fetch.returncode != 0:
            logger.warning("git fetch failed: %s", (fetch.stderr or fetch.stdout or "")[:200])
            return UpdateSnapshot(
                status=UpdateStatus.fetch_failed,
                branch=branch,
                local_commit=local,
                remote_commit=None,
                behind=0,
                ahead=0,
                can_fast_forward=False,
                dirty=dirty,
                checked_at=now,
                message_key="updates_status_fetch_failed",
                app_version=app_version,
            )

    remote_proc = _git(git_root, "rev-parse", "--short", upstream)
    remote = _read_line(remote_proc) or None
    behind = _count(git_root, f"HEAD..{upstream}")
    ahead = _count(git_root, f"{upstream}..HEAD")
    ff = _can_fast_forward(git_root, upstream) if behind > 0 else True

    if dirty:
        status = UpdateStatus.dirty_tree
        key = "updates_status_dirty_tree"
    elif behind == 0:
        status = UpdateStatus.up_to_date
        key = "updates_status_up_to_date"
    elif ahead > 0 and behind > 0:
        status = UpdateStatus.diverged
        key = "updates_status_diverged"
    elif not ff:
        status = UpdateStatus.non_fast_forward
        key = "updates_status_non_ff"
    else:
        status = UpdateStatus.update_available
        key = "updates_status_update_available"

    return UpdateSnapshot(
        status=status,
        branch=branch,
        local_commit=local,
        remote_commit=remote,
        behind=behind,
        ahead=ahead,
        can_fast_forward=ff and behind > 0,
        dirty=dirty,
        checked_at=now,
        message_key=key,
        app_version=app_version,
    )


def apply_fast_forward(root: Path, *, app_version: str) -> UpdateSnapshot:
    git_root = resolve_git_root(root)
    if git_root is None:
        now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        return _non_git_snapshot(root, app_version=app_version, checked_at=now)

    snap = check_for_updates(root, app_version=app_version, do_fetch=True)
    if snap.dirty:
        return snap
    if snap.status not in (
        UpdateStatus.update_available,
        UpdateStatus.up_to_date,
    ):
        return snap
    if snap.behind == 0:
        return snap
    upstream = _upstream(git_root)
    if not upstream:
        return snap
    merge = _git(git_root, "merge", "--ff-only", upstream)
    if merge.returncode != 0:
        logger.warning("git merge --ff-only failed: %s", (merge.stderr or "")[:300])
        now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        return UpdateSnapshot(
            status=UpdateStatus.apply_failed,
            branch=snap.branch,
            local_commit=_local_commit(git_root),
            remote_commit=snap.remote_commit,
            behind=snap.behind,
            ahead=snap.ahead,
            can_fast_forward=False,
            dirty=False,
            checked_at=now,
            message_key="updates_status_apply_failed",
            app_version=app_version,
        )
    fresh = check_for_updates(root, app_version=app_version, do_fetch=False)
    return UpdateSnapshot(
        status=UpdateStatus.apply_ok,
        branch=fresh.branch,
        local_commit=fresh.local_commit,
        remote_commit=fresh.remote_commit,
        behind=fresh.behind,
        ahead=fresh.ahead,
        can_fast_forward=False,
        dirty=fresh.dirty,
        checked_at=fresh.checked_at,
        message_key="updates_status_apply_ok",
        app_version=app_version,
    )
