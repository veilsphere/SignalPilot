"""Automated 12-locale 100% key parity, placeholder integrity, and coverage tests (Section 4)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from signalpilot.gui.i18n import SUPPORTED_LOCALES

LOCALE_DIR = Path("signalpilot/gui/locales")
PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")

ALLOWLIST_KEYS = {
    "conn_label_mtb",
    "emergency_confirm_l2_phrase",
    "emergency_confirm_l3_phrase",
    "filters_symbol_deny_placeholder",
    "lang_ar",
    "lang_de",
    "lang_en",
    "lang_es",
    "lang_fa",
    "lang_fr",
    "lang_ja",
    "lang_ko",
    "lang_pt",
    "lang_ru",
    "lang_tr",
    "lang_zh",
    "market_spot",
    "mode_banner_testnet",
    "mode_testnet",
    "operator_positions_cap_value",
    "order_explain_detail",
    "pid",
    "telegram_brand",
    "telegram_positions_line",
    "telegram_report_skip_line",
    "tg_lbl_lev",
    "tg_pnl_usdt",
    "updates_apply_phrase",
}

LOCALE_COGNATES: dict[str, set[str]] = {
    "de": {
        "audit_filter_system",
        "col_signal",
        "col_status",
        "col_symbol",
        "nav_regime_short",
        "nav_status",
        "operator_safety_l0",
        "regime_state",
        "regime_state_normal",
        "signal_field_position",
        "telegram_panel_status",
        "tg_lbl_status",
        "ui_status_more",
    },
    "fr": {
        "col_action",
        "col_actions",
        "col_signal",
        "header_protection",
        "nav_mode",
        "nav_simple",
        "order_leg_sl",
        "overview_7d_col_date",
        "pager_aria",
        "pro_kicker_settings",
        "pro_summary_total",
        "regime_source",
        "signal_field_score",
        "tg_lbl_action",
    },
    "es": {"regime_state_crisis", "telegram_bool_no"},
    "tr": {"nav_risk"},
    "pt": {"nav_regime_short", "pro_summary_total", "regime_state"},
}


def _is_allowlisted(lc: str, key: str, en_val: str) -> bool:
    if key in ALLOWLIST_KEYS or key in LOCALE_COGNATES.get(lc, set()):
        return True
    s = str(en_val).strip()
    if not s:
        return True
    stripped = PLACEHOLDER_RE.sub("", s).strip()
    if not re.search(r"[A-Za-z]", stripped):
        return True
    if re.fullmatch(r"[A-Z0-9/_-]{1,6}", s):
        return True
    return s in {
        "SignalPilot",
        "MyTraderBot",
        "KuCoin",
        "Bitunix",
        "Telegram",
        "USDT",
        "BTC",
        "ETH",
        "PnL",
        "OK",
    }


def test_all_12_locales_key_and_placeholder_parity() -> None:
    en = json.loads((LOCALE_DIR / "en.json").read_text(encoding="utf-8"))
    assert len(SUPPORTED_LOCALES) == 12
    for lc in SUPPORTED_LOCALES:
        data = json.loads((LOCALE_DIR / f"{lc}.json").read_text(encoding="utf-8"))
        assert set(data.keys()) == set(en.keys()), f"Key mismatch in {lc}"
        for k, en_val in en.items():
            en_ph = set(PLACEHOLDER_RE.findall(str(en_val)))
            lc_ph = set(PLACEHOLDER_RE.findall(str(data[k])))
            assert lc_ph == en_ph, f"Placeholder mismatch in {lc}.{k}: {lc_ph} != {en_ph}"


@pytest.mark.parametrize("lc", [loc for loc in SUPPORTED_LOCALES if loc != "en"])
def test_100_percent_effective_translation_coverage(lc: str) -> None:
    en = json.loads((LOCALE_DIR / "en.json").read_text(encoding="utf-8"))
    data = json.loads((LOCALE_DIR / f"{lc}.json").read_text(encoding="utf-8"))
    untranslated = [k for k, v in en.items() if data[k] == v and not _is_allowlisted(lc, k, str(v))]
    assert untranslated == [], (
        f"{lc} has {len(untranslated)} untranslated keys: {untranslated[:10]}"
    )
