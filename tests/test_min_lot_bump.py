"""Min-lot handling: never bump size/risk upward to meet the exchange minimum.

Audit contract (Section 2): if the planned size is below min lot, reject with
BELOW_MIN_LOT / BELOW_MIN_RISK. ``bump_to_min_lot`` may only snap up when the
min-lot risk still fits the per-trade budget; it must not raise account risk.
"""

from __future__ import annotations

from signalpilot.config import SizingConfig
from signalpilot.risk.settings import load_risk_settings
from signalpilot.risk.sizing import MarketLimits, size_position
from tests.test_risk_sizing import sig

CFG = SizingConfig()
# Equity small enough that 1% risk sizes below a 10-unit min lot (XRP-style).
_SMALL_EQUITY = 18.0
_XRP = {"entry": 0.95, "sl": 0.97}


def test_bump_off_below_min_amount() -> None:
    settings = load_risk_settings(bump_to_min_lot=False, max_risk_pct=2.0)
    s = sig(side="short", account_risk_pct=1.0, **_XRP)
    r = size_position(
        s,
        equity=_SMALL_EQUITY,
        config=CFG,
        settings=settings,
        limits=MarketLimits(min_amount=10.0, amount_step=1.0),
    )
    assert not r.ok and r.reject_reason == "below_min_amount"


def test_bump_on_risk_under_cap_uses_min_lot() -> None:
    settings = load_risk_settings(bump_to_min_lot=True, max_risk_pct=2.0)
    s = sig(side="short", account_risk_pct=1.0, **_XRP)
    r = size_position(
        s,
        equity=_SMALL_EQUITY,
        config=CFG,
        settings=settings,
        limits=MarketLimits(min_amount=10.0, amount_step=1.0),
    )
    # Min lot would exceed the 1% budget on this equity; upward risk bump is forbidden.
    assert not r.ok
    assert r.reject_reason in {"BELOW_MIN_LOT", "BELOW_MIN_RISK"}


def test_bump_on_risk_over_max_still_rejects() -> None:
    settings = load_risk_settings(bump_to_min_lot=True, max_risk_pct=1.0)
    s = sig(side="short", entry=1.0, sl=1.05, account_risk_pct=1.0)
    r = size_position(
        s,
        equity=50.0,
        config=CFG,
        settings=settings,
        limits=MarketLimits(min_amount=10.0, amount_step=1.0),
    )
    assert not r.ok and r.reject_reason in {"BELOW_MIN_LOT", "BELOW_MIN_RISK"}


def test_bump_follow_api_snap_path() -> None:
    settings = load_risk_settings(bump_to_min_lot=True, max_risk_pct=2.0)
    s = sig(side="short", account_risk_pct=1.0, **_XRP)
    r = size_position(
        s,
        equity=_SMALL_EQUITY,
        config=CFG,
        settings=settings,
        limits=MarketLimits(min_amount=10.0, amount_step=1.0),
        follow_api=True,
    )
    assert not r.ok
    assert r.reject_reason in {"BELOW_MIN_LOT", "BELOW_MIN_RISK"}
