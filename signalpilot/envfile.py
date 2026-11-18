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
        out[key] = value
    return out


def resolve_env_path(path: Path | str | None = None) -> Path | None:
    if path is not None:
        return Path(path)
    configured = os.environ.get(ENV_FILE_VAR)
    if configured is not None:
        return Path(configured) if configured.strip() else None
    return Path(".env")


def load_env_file(path: Path | str | None = None) -> EnvLoadResult:
    """Load SIGNALPILOT_* variables from ``.env`` without overriding the environment."""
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
        if key in os.environ:
            kept.append(key)
            continue
        os.environ[key] = value
        loaded.append(key)
    return EnvLoadResult(path=target, loaded=loaded, kept_existing=kept)
