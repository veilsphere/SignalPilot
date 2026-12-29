"""Tiny ``.env`` loader (no extra dependency).

Rules:
  * Only ``SIGNALPILOT_*`` keys are loaded; anything else in the file is ignored.
  * Variables already present in the environment always win (never overridden).
  * Empty values (``KEY=``) are treated as unset and skipped.
  * Values are never logged or returned - only key names.

Path: explicit argument, else ``SIGNALPILOT_ENV_FILE`` (empty string disables loading),
else ``./.env``. A missing file is a no-op.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from signalpilot.security.at_rest import decrypt_if_needed, encrypt_if_enabled

ENV_PREFIX = "SIGNALPILOT_"
ENV_FILE_VAR = "SIGNALPILOT_ENV_FILE"
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class EnvLoadResult:
    path: Path | None = None
    loaded: list[str] = field(default_factory=list)  # names newly set from the file
    kept_existing: list[str] = field(default_factory=list)  # names already in the environment


def parse_env_text(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines. Supports comments, ``export``, quotes, inline `` #`` comments."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export ") or s.startswith("export\t"):
            s = s[7:].lstrip()
        key, sep, value = s.partition("=")
        key = key.strip()
        if not sep or not _KEY_RE.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            m = re.search(r"\s#", value)
            if m:
                value = value[: m.start()].rstrip()
        out[key] = decrypt_if_needed(value)
    return out


def resolve_env_path(path: Path | str | None = None) -> Path | None:
    if path is not None:
        return Path(path)
    configured = os.environ.get(ENV_FILE_VAR)
    if configured is not None:
        return Path(configured) if configured.strip() else None
    return Path(".env")


def load_env_file(path: Path | str | None = None, *, override: bool = False) -> EnvLoadResult:
    """Load SIGNALPILOT_* variables from ``.env`` without overriding the environment.

    ``override=True`` (used when reloading after settings are saved) replaces values
    already present in ``os.environ`` with the current non-empty values from the file.
    """
    target = resolve_env_path(path)
    if target is None or not target.is_file():
        return EnvLoadResult(path=None)
    try:
        values = parse_env_text(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return EnvLoadResult(path=None)
    loaded: list[str] = []
    kept: list[str] = []
    for key, value in values.items():
        if not key.startswith(ENV_PREFIX) or key == ENV_FILE_VAR or value == "":
            continue
        if key in os.environ and not (override and os.environ.get(key) != value):
            kept.append(key)
            continue
        os.environ[key] = value
        loaded.append(key)
    return EnvLoadResult(path=target, loaded=loaded, kept_existing=kept)


def mask_secret(value: str | None, *, show: int = 4) -> str:
    """Return a masked form suitable for UI (never the full secret)."""
    if not value:
        return ""
    if len(value) <= show:
        return "•" * len(value)
    return f"{value[:show]}…{'•' * min(8, len(value) - show)}"


def secure_file_perms(path: Path) -> None:
    """Best-effort owner-only permissions (chmod 600). No-op / soft on Windows."""
    try:
        os.chmod(path, 0o600)
    except (OSError, NotImplementedError):
        pass


def read_env_map(path: Path | str | None = None) -> dict[str, str]:
    """Read SIGNALPILOT_* keys from a ``.env`` file without mutating ``os.environ``."""
    target = resolve_env_path(path)
    if target is None or not target.is_file():
        return {}
    try:
        values = parse_env_text(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return {}
    return {
        k: v
        for k, v in values.items()
        if k.startswith(ENV_PREFIX) and k != ENV_FILE_VAR and v != ""
    }


def upsert_env_keys(
    updates: dict[str, str | None],
    path: Path | str | None = None,
    *,
    skip_empty: bool = True,
) -> Path:
    """Merge keys into ``.env`` (create if missing). Values are never logged.

    ``None`` or empty string with ``skip_empty=True`` leaves an existing key unchanged
    (used when the GUI form submits blank = keep previous secret).
    """
    target = resolve_env_path(path) or Path(".env")
    existing: dict[str, str] = {}
    header_lines: list[str] = []
    if target.is_file():
        try:
            text = target.read_text(encoding="utf-8")
            existing = parse_env_text(text)
            for line in text.splitlines():
                s = line.strip()
                if s.startswith("#") or not s:
                    header_lines.append(line)
                else:
                    break
        except (OSError, UnicodeDecodeError):
            existing = {}

    for key, value in updates.items():
        if not key.startswith(ENV_PREFIX) or not _KEY_RE.match(key):
            continue
        if value is None or (skip_empty and value == ""):
            continue
        existing[key] = encrypt_if_enabled(key, value)

    # Preserve a short comment header; rewrite SIGNALPILOT_* body deterministically.
    body_keys = sorted(k for k in existing if k.startswith(ENV_PREFIX))
    lines: list[str] = []
    if header_lines:
        lines.extend(header_lines)
        if lines and lines[-1].strip() != "":
            lines.append("")
    else:
        lines.extend(
            [
                "# SignalPilot secrets — never commit this file.",
                "# Permissions tip: chmod 600 .env",
                "",
            ]
        )
    for key in body_keys:
        val = existing[key]
        # Quote when needed to survive spaces / hashes.
        if any(ch in val for ch in (" ", "#", "'", '"')) or val != val.strip():
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{key}="{escaped}"')
        else:
            lines.append(f"{key}={val}")
    lines.append("")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines), encoding="utf-8")
    secure_file_perms(target)
    return target
