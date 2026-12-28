"""Persist per-chat Telegram locale under the data dir (gitignored)."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from signalpilot.gui.i18n import DEFAULT_LANG, is_supported

logger = logging.getLogger(__name__)

_LANG_FILE = "telegram_lang.json"
_DEFAULT_KEY = "default"

# data_dir resolved path string -> (mtime, raw store)
_store_cache: dict[str, tuple[float, dict[str, str]]] = {}


def lang_store_path(data_dir: Path) -> Path:
    return Path(data_dir) / _LANG_FILE


def clear_lang_store_cache() -> None:
    _store_cache.clear()


def _normalize_code(lang: str) -> str:
    code = str(lang or "").lower().split("-", 1)[0]
    if is_supported(code):
        return code
    return DEFAULT_LANG


def _read_store_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("telegram lang store unreadable")
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, val in raw.items():
        code = _normalize_code(str(val or ""))
        out[str(key)] = code
    return out


def _store_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime if path.is_file() else 0.0
    except OSError:
        return 0.0


def _load_store(data_dir: Path) -> dict[str, str]:
    path = lang_store_path(data_dir).resolve()
    key = str(path)
    mtime = _store_mtime(path)
    hit = _store_cache.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    store = _read_store_file(path)
    _store_cache[key] = (mtime, store)
    return store


def _atomic_write_store(path: Path, store: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serializable = {str(k): v for k, v in sorted(store.items(), key=lambda item: item[0])}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(serializable, indent=0), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    _store_cache[str(path.resolve())] = (_store_mtime(path), dict(store))


def resolve_chat_language(data_dir: Path, chat_id: int) -> str:
    store = _load_store(Path(data_dir))
    cid = str(int(chat_id))
    if cid in store:
        return store[cid]
    default = store.get(_DEFAULT_KEY)
    if default and is_supported(default):
        return default
    return DEFAULT_LANG


def alert_lang_for_config(cfg: Any) -> str:
    data_dir = Path(getattr(cfg, "data_dir", "data"))
    notif = getattr(cfg, "notifications", None)
    chat_ids = list(getattr(notif, "telegram_chat_ids", None) or [])
    cid = int(chat_ids[0]) if chat_ids else 0
    return resolve_chat_language(data_dir, cid)


def load_chat_languages(data_dir: Path) -> dict[int, str]:
    store = _load_store(Path(data_dir))
    out: dict[int, str] = {}
    for key, val in store.items():
        if key == _DEFAULT_KEY:
            continue
        try:
            cid = int(key)
        except (TypeError, ValueError):
            continue
        if is_supported(val):
            out[cid] = val
    return out


def save_chat_language(data_dir: Path, chat_id: int, lang: str) -> None:
    code = _normalize_code(lang)
    path = lang_store_path(data_dir)
    store = _read_store_file(path)
    store[str(int(chat_id))] = code
    _atomic_write_store(path, store)


def set_operator_language(data_dir: Path, lang: str, chat_ids: Iterable[int]) -> None:
    code = _normalize_code(lang)
    path = lang_store_path(data_dir)
    store = _read_store_file(path)
    store[_DEFAULT_KEY] = code
    for cid in chat_ids:
        store[str(int(cid))] = code
    _atomic_write_store(path, store)


def save_default_language(data_dir: Path, lang: str) -> None:
    code = _normalize_code(lang)
    path = lang_store_path(data_dir)
    store = _read_store_file(path)
    store[_DEFAULT_KEY] = code
    _atomic_write_store(path, store)
