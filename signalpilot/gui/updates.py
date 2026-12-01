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


def _local_commit(root: Path) -> str:
    proc = _git(root, "rev-parse", "--short", "HEAD")
    return _read_line(proc) or "unknown"


def _current_branch(root: Path) -> str:
    proc = _git(root, "symbolic-ref", "--short", "HEAD")
    return _read_line(proc) or "HEAD"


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


def check_for_updates(root: Path, *, app_version: str, do_fetch: bool = True) -> UpdateSnapshot:
    now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    branch = _current_branch(root)
    local = _local_commit(root)
    upstream = _upstream(root)
    dirty = working_tree_dirty(root)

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
        fetch = _git(root, "fetch", "origin")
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

    remote_proc = _git(root, "rev-parse", "--short", upstream)
    remote = _read_line(remote_proc) or None
    behind = _count(root, f"HEAD..{upstream}")
    ahead = _count(root, f"{upstream}..HEAD")
    ff = _can_fast_forward(root, upstream) if behind > 0 else True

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
    upstream = _upstream(root)
    if not upstream:
        return snap
    merge = _git(root, "merge", "--ff-only", upstream)
    if merge.returncode != 0:
        logger.warning("git merge --ff-only failed: %s", (merge.stderr or "")[:300])
        now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        return UpdateSnapshot(
            status=UpdateStatus.apply_failed,
            branch=snap.branch,
            local_commit=_local_commit(root),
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