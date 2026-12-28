"""Cache-busted URLs for vendored GUI static files."""

from __future__ import annotations

import hashlib
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"

_version_cache: dict[str, tuple[int, int, str]] = {}


def _file_version(path: Path) -> str:
    stat = path.stat()
    key = str(path)
    cached = _version_cache.get(key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    _version_cache[key] = (stat.st_mtime_ns, stat.st_size, digest)
    return digest


def asset_url(name: str) -> str:
    """Return ``/static/<name>?v=<content-hash>`` for cache busting."""
    rel = name.lstrip("/")
    if rel.startswith("static/"):
        rel = rel[len("static/") :]
    path = (STATIC_DIR / rel).resolve()
    static_root = STATIC_DIR.resolve()
    if not str(path).startswith(str(static_root)) or not path.is_file():
        return f"/static/{rel}"
    return f"/static/{rel}?v={_file_version(path)}"
