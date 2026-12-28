"""Dashboard i18n: JSON catalogs per locale, English source + fallback.

Locales match mytraderbot.online: en, fa, ar, tr, ru, de, es, fr, zh, pt, ja, ko.
Default / primary language is English. fa and ar use RTL.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Final

LOCALES_DIR: Final[Path] = Path(__file__).resolve().parent / "locales"

SUPPORTED_LOCALES: Final[tuple[str, ...]] = (
    "en",
    "fa",
    "ar",
    "tr",
    "ru",
    "de",
    "es",
    "fr",
    "zh",
    "pt",
    "ja",
    "ko",
)

DEFAULT_LANG: Final[str] = "en"
RTL_LOCALES: Final[frozenset[str]] = frozenset({"fa", "ar"})
LANG_COOKIE: Final[str] = "lang"
THEME_COOKIE: Final[str] = "theme"

# Native labels for the language switcher (stable even if catalogs change).
LANG_NATIVE: Final[dict[str, str]] = {
    "en": "English",
    "fa": "فارسی",
    "ar": "العربية",
    "tr": "Türkçe",
    "ru": "Русский",
    "de": "Deutsch",
    "es": "Español",
    "fr": "Français",
    "zh": "中文",
    "pt": "Português",
    "ja": "日本語",
    "ko": "한국어",
}

_ACCEPT_RE = re.compile(r"^\s*([A-Za-z]{2,8})(?:-[A-Za-z0-9]+)?\s*(?:;q=([0-9.]+))?")


def is_supported(code: str | None) -> bool:
    return bool(code) and code in SUPPORTED_LOCALES


def normalize_lang(code: str | None) -> str:
    if not code:
        return DEFAULT_LANG
    raw = code.strip().lower().replace("_", "-")
    primary = raw.split("-", 1)[0]
    if primary in SUPPORTED_LOCALES:
        return primary
    # zh-CN / zh-TW → zh
    if primary.startswith("zh"):
        return "zh"
    return DEFAULT_LANG


def dir_for(lang: str) -> str:
    return "rtl" if lang in RTL_LOCALES else "ltr"


@lru_cache(maxsize=1)
def _english() -> dict[str, str]:
    return _load_file(DEFAULT_LANG)


def _load_file(lang: str) -> dict[str, str]:
    path = LOCALES_DIR / f"{lang}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"locale {lang} must be a JSON object")
    return {str(k): str(v) for k, v in data.items()}


@lru_cache(maxsize=32)
def load_catalog(lang: str) -> dict[str, str]:
    code = normalize_lang(lang)
    en = _english()
    if code == DEFAULT_LANG:
        return dict(en)
    try:
        partial = _load_file(code)
    except FileNotFoundError:
        return dict(en)
    merged = dict(en)
    for key, value in partial.items():
        if value:
            merged[key] = value
    return merged


def english_keys() -> frozenset[str]:
    return frozenset(_english().keys())


def catalog_keys(lang: str) -> frozenset[str]:
    path = LOCALES_DIR / f"{normalize_lang(lang)}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return frozenset(str(k) for k in data)


def t(key: str, lang: str | None = None) -> str:
    catalog = load_catalog(lang or DEFAULT_LANG)
    if key in catalog:
        return catalog[key]
    en = _english()
    return en.get(key, key)


def parse_accept_language(header: str | None) -> str:
    """Pick the best supported locale from an Accept-Language header."""
    if not header:
        return DEFAULT_LANG
    scored: list[tuple[float, str]] = []
    for part in header.split(","):
        m = _ACCEPT_RE.match(part.strip())
        if not m:
            continue
        tag = m.group(1).lower()
        try:
            q = float(m.group(2) or "1")
        except ValueError:
            continue
        if not (0 < q <= 1):
            continue
        if is_supported(tag):
            scored.append((q, tag))
    if not scored:
        return DEFAULT_LANG
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def resolve_lang(
    *,
    cookie: str | None,
    accept_language: str | None,
    default: str = DEFAULT_LANG,
) -> str:
    if cookie and is_supported(cookie):
        return cookie
    if cookie:
        normalized = normalize_lang(cookie)
        if is_supported(normalized) and cookie.strip().lower().startswith(normalized):
            return normalized
    detected = parse_accept_language(accept_language)
    if is_supported(detected):
        return detected
    return normalize_lang(default)


def locale_choices() -> list[dict[str, str]]:
    return [
        {
            "code": code,
            "native": LANG_NATIVE[code],
            "dir": dir_for(code),
        }
        for code in SUPPORTED_LOCALES
    ]


def clear_catalog_cache() -> None:
    load_catalog.cache_clear()
    _english.cache_clear()


__all__ = [
    "DEFAULT_LANG",
    "LANG_COOKIE",
    "LANG_NATIVE",
    "LOCALES_DIR",
    "RTL_LOCALES",
    "SUPPORTED_LOCALES",
    "THEME_COOKIE",
    "catalog_keys",
    "clear_catalog_cache",
    "dir_for",
    "english_keys",
    "is_supported",
    "load_catalog",
    "locale_choices",
    "normalize_lang",
    "parse_accept_language",
    "resolve_lang",
    "t",
]
