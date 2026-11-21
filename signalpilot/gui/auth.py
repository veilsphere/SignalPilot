"""Dashboard auth (required when not bound to loopback) + CSRF + password hashing."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from pathlib import Path

from starlette.requests import Request

_PASSWORD_FILE = ".gui_password"
_SESSION_SECRET_FILE = ".gui_session_secret"
_CSRF_SESSION_KEY = "csrf_token"
_AUTH_SESSION_KEY = "authenticated"
LIVE_CONFIRM_PHRASE = "I UNDERSTAND THE RISKS"


def is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    return h in ("127.0.0.1", "localhost", "::1")


def password_path(data_dir: Path) -> Path:
    return Path(data_dir) / _PASSWORD_FILE


def session_secret_path(data_dir: Path) -> Path:
    return Path(data_dir) / _SESSION_SECRET_FILE


def ensure_session_secret(data_dir: Path) -> str:
    path = session_secret_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    secret = secrets.token_urlsafe(48)
    path.write_text(secret + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except (OSError, NotImplementedError):
        pass
    return secret


def _hash_password(password: str, *, salt: bytes | None = None) -> str:
    salt_b = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt_b, n=2**14, r=8, p=1, dklen=32
    )
    return f"scrypt${salt_b.hex()}${digest.hex()}"


def set_password(data_dir: Path, password: str) -> None:
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    path = password_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_hash_password(password) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except (OSError, NotImplementedError):
        pass


def password_is_set(data_dir: Path) -> bool:
    return password_path(data_dir).is_file()


def verify_password(data_dir: Path, password: str) -> bool:
    path = password_path(data_dir)
    if not path.is_file():
        return False
    stored = path.read_text(encoding="utf-8").strip()
    try:
        algo, salt_hex, digest_hex = stored.split("$", 2)
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    salt = bytes.fromhex(salt_hex)
    candidate = _hash_password(password, salt=salt)
    return hmac.compare_digest(candidate, stored)


def require_auth_for_bind(host: str) -> bool:
    return not is_loopback_host(host)


def is_authenticated(request: Request, *, auth_required: bool) -> bool:
    if not auth_required:
        return True
    return bool(request.session.get(_AUTH_SESSION_KEY))


def mark_authenticated(request: Request) -> None:
    request.session[_AUTH_SESSION_KEY] = True


def clear_authenticated(request: Request) -> None:
    request.session.pop(_AUTH_SESSION_KEY, None)


def issue_csrf(request: Request) -> str:
    token = secrets.token_urlsafe(32)
    request.session[_CSRF_SESSION_KEY] = token
    return token


def validate_csrf(request: Request, token: str | None) -> bool:
    expected = request.session.get(_CSRF_SESSION_KEY)
    if not expected or not token:
        return False
    return hmac.compare_digest(str(expected), str(token))
