"""Persist per-chat Telegram locale under the data dir (gitignored)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from signalpilot.gui.i18n import DEFAULT_LANG, SUPPORTED_LOCALES, is_supported

logger = logging.getLogger(__name__)

_LANG_FILE = "telegram_lang.json"


def lang_store_path(data_dir: Path) -> Path:
    return Path(data_dir) / _LANG_FILE


def load_chat_languages(data_dir: Path) -> dict[int, str]:
    path = lang_store_path(data_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("telegram lang store unreadable")
        return {}
    out: dict[int, str] = {}
    if not isinstance(raw, dict):
        return {}
    for key, val in raw.items():
        try:
            cid = int(key)
        except (TypeError, ValueError):
            continue
        code = str(val or "").lower().split("-", 1)[0]
        if is_supported(code):
            out[cid] = code
    return out


def save_chat_language(data_dir: Path, chat_id: int, lang: str) -> None:
    code = lang.lower().split("-", 1)[0]
    if not is_supported(code):
        code = DEFAULT_LANG
    store = load_chat_languages(data_dir)
    store[int(chat_id)] = code
    path = lang_store_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    serializable = {str(k): v for k, v in store.items()}
    path.write_text(json.dumps(serializable, indent=0, sort_keys=True), encoding="utf-8")