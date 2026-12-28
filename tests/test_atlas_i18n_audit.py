"""Automated 12-locale key parity, placeholder integrity, and core translation tests (A09)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from signalpilot.gui.i18n import SUPPORTED_LOCALES

LOCALE_DIR = Path("signalpilot/gui/locales")
PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")

CORE_TRANSLATED_KEYS = (
    "nav_group_dashboard",
    "nav_group_settings",
    "nav_group_signals",
    "operator_safety_title",
    "operator_stops_title",
    "operator_entries_title",
    "risk_breakdown_title",
    "risk_reason_portfolio_cap",
    "reason_entry_expired",
    "reason_unknown",
)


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


@pytest.mark.parametrize("lc", [l for l in SUPPORTED_LOCALES if l != "en"])
def test_core_operator_and_reason_keys_translated(lc: str) -> None:
    en = json.loads((LOCALE_DIR / "en.json").read_text(encoding="utf-8"))
    data = json.loads((LOCALE_DIR / f"{lc}.json").read_text(encoding="utf-8"))
    for key in CORE_TRANSLATED_KEYS:
        assert data[key] != en[key], f"{lc}.{key} still equal to EN"
