"""Dashboard auth (always on) + CSRF + password hashing + login rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from starlette.requests import Request

_PASSWORD_FILE = ".gui_password"
_AUTH_JSON_FILE = "gui_auth.json"
_SESSION_SECRET_FILE = ".gui_session_secret"
_CSRF_SESSION_KEY = "csrf_token"
_AUTH_SESSION_KEY = "authenticated"
LIVE_CONFIRM_PHRASE = "I UNDERSTAND THE RISKS"
GUI_USERNAME = "admin"

_MAX_FAILURES = 5
_LOCKOUT_SECONDS = 60.0
_RATE_LIMIT_FILE = ".gui_login_rate.json"
_login_failures: dict[str, tuple[int, float]] = {}
_login_rate_data_dir: Path | None = None


def is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    return h in ("127.0.0.1", "localhost", "::1")


def password_path(data_dir: Path) -> Path:
    return Path(data_dir) / _PASSWORD_FILE


def auth_store_path(data_dir: Path) -> Path:
    return Path(data_dir) / _AUTH_JSON_FILE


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


def _env_password_hash() -> str | None:
    raw = os.environ.get("SIGNALPILOT_GUI_PASSWORD_HASH", "").strip()
    return raw or None


def _read_stored_hash(data_dir: Path) -> str | None:
    env_hash = _env_password_hash()
    if env_hash:
        return env_hash
    auth_path = auth_store_path(data_dir)
    if auth_path.is_file():
        try:
            payload = json.loads(auth_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                stored = str(payload.get("password_hash", "")).strip()
                if stored:
                    return stored
        except (json.JSONDecodeError, OSError):
            pass
    legacy = password_path(data_dir)
    if legacy.is_file():
        return legacy.read_text(encoding="utf-8").strip()
    return None


def set_password(data_dir: Path, password: str) -> None:
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    path = auth_store_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    hashed = _hash_password(password)
    payload = {"username": GUI_USERNAME, "password_hash": hashed}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except (OSError, NotImplementedError):
        pass
    legacy = password_path(data_dir)
    if legacy.is_file():
        try:
            legacy.unlink()
        except OSError:
            pass


def password_is_set(data_dir: Path) -> bool:
    return _read_stored_hash(data_dir) is not None


def _verify_hash(stored: str, password: str) -> bool:
    try:
        algo, salt_hex, digest_hex = stored.split("$", 2)
    except ValueError:
        return False
    if algo != "scrypt":
        return False
    salt = bytes.fromhex(salt_hex)
    candidate = _hash_password(password, salt=salt)
    return hmac.compare_digest(candidate, stored)


def verify_password(data_dir: Path, password: str) -> bool:
    stored = _read_stored_hash(data_dir)
    if not stored:
        return False
    return _verify_hash(stored, password)


def verify_username(username: str) -> bool:
    candidate = (username or "").strip()
    if len(candidate) != len(GUI_USERNAME):
        hmac.compare_digest(GUI_USERNAME, GUI_USERNAME)
        return False
    return hmac.compare_digest(candidate, GUI_USERNAME)


def client_ip(request: Request) -> str:
    from signalpilot.gui.http_security import client_ip_from_request

    return client_ip_from_request(request)


def _rate_limit_path(data_dir: Path) -> Path:
    return Path(data_dir) / _RATE_LIMIT_FILE


def _persist_login_failures(data_dir: Path) -> None:
    path = _rate_limit_path(data_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        serializable = {
            ip: {"failures": f, "locked_until": lu}
            for ip, (f, lu) in _login_failures.items()
        }
        path.write_text(json.dumps(serializable, indent=2) + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except (OSError, NotImplementedError):
            pass
    except OSError:
        pass


def load_login_failures(data_dir: Path) -> None:
    """Load rate-limit state from disk (survives GUI restarts)."""
    global _login_rate_data_dir
    _login_rate_data_dir = Path(data_dir)
    _login_failures.clear()
    path = _rate_limit_path(data_dir)
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    if not isinstance(raw, dict):
        return
    now = time.time()
    for ip, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        failures = int(entry.get("failures", 0))
        locked_until = float(entry.get("locked_until", 0.0))
        if locked_until and locked_until <= now:
            continue
        _login_failures[str(ip)] = (failures, locked_until)


def is_login_locked(ip: str) -> bool:
    entry = _login_failures.get(ip)
    if not entry:
        return False
    _, locked_until = entry
    if locked_until <= 0:
        return False
    now = time.time()
    if locked_until > now:
        return True
    _login_failures.pop(ip, None)
    if _login_rate_data_dir is not None:
        _persist_login_failures(_login_rate_data_dir)
    return False


def record_login_failure(ip: str) -> None:
    now = time.time()
    failures, locked_until = _login_failures.get(ip, (0, 0.0))
    if locked_until > now:
        return
    failures += 1
    if failures >= _MAX_FAILURES:
        _login_failures[ip] = (failures, now + _LOCKOUT_SECONDS)
    else:
        _login_failures[ip] = (failures, 0.0)
    if _login_rate_data_dir is not None:
        _persist_login_failures(_login_rate_data_dir)


def clear_login_failures(ip: str) -> None:
    _login_failures.pop(ip, None)
    if _login_rate_data_dir is not None:
        _persist_login_failures(_login_rate_data_dir)


def require_auth_for_bind(host: str) -> bool:
    """Dashboard login is always required (even on loopback)."""
    _ = host
    return True


def is_authenticated(request: Request, *, auth_required: bool) -> bool:
    if not auth_required:
        return True
    return bool(request.session.get(_AUTH_SESSION_KEY))


def mark_authenticated(request: Request) -> None:
    request.session[_AUTH_SESSION_KEY] = True


def clear_authenticated(request: Request) -> None:
    request.session.pop(_AUTH_SESSION_KEY, None)
    request.session.pop(_CSRF_SESSION_KEY, None)


def clear_session(request: Request) -> None:
    request.session.clear()


def issue_csrf(request: Request) -> str:
    existing = request.session.get(_CSRF_SESSION_KEY)
    if existing:
        return str(existing)
    token = secrets.token_urlsafe(32)
    request.session[_CSRF_SESSION_KEY] = token
    return token


def validate_csrf(request: Request, token: str | None) -> bool:
    expected = request.session.get(_CSRF_SESSION_KEY)
    if not expected or not token:
        return False
    return hmac.compare_digest(str(expected), str(token))


def session_https_only() -> bool:
    raw = os.environ.get("SIGNALPILOT_GUI_HTTPS", "").strip().lower()
    return raw in ("1", "true", "yes", "on")