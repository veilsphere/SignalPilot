"""Locale catalog parity, language switcher, Accept-Language, and RTL."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from signalpilot.gui.app import create_app
from tests.gui_login_helpers import ensure_gui_password_and_login
from signalpilot.gui.i18n import (
    DEFAULT_LANG,
    RTL_LOCALES,
    SUPPORTED_LOCALES,
    catalog_keys,
    dir_for,
    english_keys,
    parse_accept_language,
    resolve_lang,
    t,
)


@pytest.fixture
def gui_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    (tmp_path / "configs").mkdir()
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture
def client(gui_root: Path) -> Iterator[TestClient]:
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    with TestClient(app) as c:
        ensure_gui_password_and_login(c, gui_root / "data")
        yield c


def test_every_locale_has_every_english_key() -> None:
    en_keys = english_keys()
    assert en_keys
    assert DEFAULT_LANG == "en"
    for code in SUPPORTED_LOCALES:
        keys = catalog_keys(code)
        missing = sorted(en_keys - keys)
        extra = sorted(keys - en_keys)
        assert not missing, f"{code} missing keys: {missing}"
        assert not extra, f"{code} extra keys: {extra}"


def test_supported_locales_match_mytraderbot() -> None:
    assert SUPPORTED_LOCALES == (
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
    assert RTL_LOCALES == frozenset({"fa", "ar"})


def test_dir_for_rtl() -> None:
    assert dir_for("fa") == "rtl"
    assert dir_for("ar") == "rtl"
    assert dir_for("en") == "ltr"
    assert dir_for("de") == "ltr"


def test_accept_language_detection() -> None:
    assert parse_accept_language("fa-IR,fa;q=0.9,en;q=0.8") == "fa"
    assert parse_accept_language("ar,en;q=0.5") == "ar"
    assert parse_accept_language("zh-CN,zh;q=0.9") == "zh"
    assert parse_accept_language("xx-YY,en;q=0.1") == "en"
    assert parse_accept_language(None) == "en"


def test_resolve_prefers_cookie() -> None:
    assert resolve_lang(cookie="ja", accept_language="fa") == "ja"
    assert resolve_lang(cookie=None, accept_language="de-DE,en;q=0.5") == "de"


def test_language_switcher_sets_cookie_and_rtl(client: TestClient) -> None:
    r = client.get("/lang/fa", follow_redirects=False)
    assert r.status_code == 303
    assert r.cookies.get("lang") == "fa"
    page = client.get("/", headers={"Cookie": "lang=fa"})
    assert page.status_code == 200
    assert 'lang="fa"' in page.text
    assert 'dir="rtl"' in page.text
    assert "وضعیت" in page.text or "سیگنال" in page.text


def test_arabic_rtl_and_english_default(client: TestClient) -> None:
    client.cookies.set("lang", "ar")
    page = client.get("/")
    assert page.status_code == 200
    assert 'dir="rtl"' in page.text
    assert 'lang="ar"' in page.text

    client.cookies.set("lang", "en")
    en = client.get("/")
    assert en.status_code == 200
    assert 'dir="ltr"' in en.text
    assert t("nav_dashboard", "en") in en.text


def test_accept_language_sets_cookie_on_first_visit(gui_root: Path) -> None:
    app = create_app(
        host="127.0.0.1",
        root=gui_root,
        config_path=gui_root / "configs" / "local.yaml",
        env_path=gui_root / ".env",
        data_dir=gui_root / "data",
        default_lang="en",
    )
    with TestClient(app) as fresh:
        r = fresh.get(
            "/", headers={"Accept-Language": "tr-TR,tr;q=0.9"}, follow_redirects=False
        )
        assert r.status_code == 303
        assert fresh.cookies.get("lang") == "tr"
        login = fresh.get("/login")
        assert 'lang="tr"' in login.text


def test_translations_fallback_and_trading_terms() -> None:
    assert t("btn_kill", "en") == "Kill switch"
    assert "stop-loss" in t("tip_stop_loss", "en").lower() or "Stop-loss" in t(
        "tip_stop_loss", "en"
    )
    assert "leverage" in t("risk_leverage", "de").lower() or "Hebel" in t(
        "risk_leverage", "de"
    )
    # Unknown key returns key itself after fallback miss.
    assert t("___missing___", "en") == "___missing___"


def test_theme_toggle_cookie(client: TestClient) -> None:
    r = client.get("/theme/light", follow_redirects=False)
    assert r.status_code == 303
    assert r.cookies.get("theme") == "light" or client.cookies.get("theme") == "light"
    page = client.get("/", headers={"Cookie": "theme=light; lang=en"})
    assert 'data-theme="light"' in page.text


def test_pages_have_no_cdn_and_use_vendored_assets(client: TestClient) -> None:
    page = client.get("/")
    assert "unpkg.com" not in page.text
    assert "fonts.googleapis.com" not in page.text
    assert "cdn.jsdelivr.net" not in page.text
    assert "/static/vendor/htmx.min.js" in page.text
    assert "/static/style.css" in page.text


def test_self_hosted_vazirmatn_fonts(client: TestClient) -> None:
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert "@font-face" in css.text
    assert "/static/fonts/Vazirmatn-Regular.woff2" in css.text
    reg = client.get("/static/fonts/Vazirmatn-Regular.woff2")
    assert reg.status_code == 200
    assert reg.headers.get("content-type", "").startswith("font/")


def test_setup_shows_optional_keys_hint(client: TestClient) -> None:
    simple = client.get("/setup")
    assert simple.status_code == 200
    assert t("simple_intro", "en") in simple.text
    client.get("/view/pro", follow_redirects=True)
    page = client.get("/setup")
    assert page.status_code == 200
    assert t("hint_setup_optional", "en") in page.text


def test_fa_user_panel_nav_strings(client: TestClient) -> None:
    client.get("/view/pro", follow_redirects=True)
    client.cookies.set("lang", "fa")
    page = client.get("/")
    assert page.status_code == 200
    assert t("nav_positions", "fa") in page.text
    assert t("nav_reports", "fa") in page.text
    assert t("nav_unknown", "fa") in page.text
    assert t("pro_hero_title", "fa") in page.text
    assert "Positions" not in page.text
    assert "Performance" not in page.text
    assert ">UNKNOWN<" not in page.text

def test_nav_unknown_is_localized_not_status_token() -> None:
    """The /system/unknown page is real; the sidebar must not show the raw UNKNOWN status."""
    for code in SUPPORTED_LOCALES:
        label = t("nav_unknown", code)
        heading = t("panel_heading_unknown", code)
        unresolved = t("unknown_unresolved", code)
        assert label.strip(), f"{code} nav_unknown is empty"
        assert heading.strip(), f"{code} panel_heading_unknown is empty"
        assert unresolved.strip(), f"{code} unknown_unresolved is empty"
        assert label != "UNKNOWN", f"{code} nav_unknown still uses the raw status token"
        assert heading != "UNKNOWN", f"{code} panel_heading_unknown still uses the raw status token"
        assert heading != "UNKNOWN orders", f"{code} panel_heading_unknown is still untranslated"
        assert unresolved != "UNKNOWN", f"{code} unknown_unresolved still uses the raw status token"
        assert unresolved != "Unresolved UNKNOWN", f"{code} unknown_unresolved is still untranslated"
    assert t("nav_unknown", "en") == "Needs review"
    assert t("nav_unknown", "fa") == "نیاز به بررسی"
    assert t("panel_heading_unknown", "en") == "Unconfirmed orders"
    assert t("panel_heading_unknown", "fa") == "سفارش‌های تأییدنشده"


def test_fa_dashboard_copy_is_translated() -> None:
    """Persian leftovers on general dashboard copy; regime keys are owned elsewhere."""
    samples = (
        "intro_overview_connections",
        "overview_results_title",
        "results_no_history",
        "logs_empty_help",
        "intro_signals",
    )
    for key in samples:
        fa = t(key, "fa")
        en = t(key, "en")
        assert fa != en, key
        assert fa

