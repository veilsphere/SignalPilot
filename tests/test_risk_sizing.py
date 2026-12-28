"""Per-strategy account-risk sizing: math, fallbacks, overrides, caps, rounding, BE release."""

from __future__ import annotations

import logging
import math
from pathlib import Path

import pytest

from signalpilot.config import AppConfig, ConfigError, Mode, SizingConfig
from signalpilot.execution.manager import ExecutionManager
from signalpilot.risk.settings import (
    RiskSizingSettings,
    load_risk_settings,
    parse_risk_overrides,
)
from signalpilot.risk.sizing import (
    MarketLimits,
    PositionSizer,
    floor_to_step,
    resolve_account_risk_pct,
    size_position,
)
from signalpilot.signals.models import NormalizedSignal, normalize_signal

EQUITY = 10_000.0
_ENV_VARS = (
    "DEFAULT_RISK_PCT",
    "MIN_RISK_PCT",
    "MAX_RISK_PCT",
    "RISK_OVERRIDES",
    "MAX_TOTAL_OPEN_RISK_PCT",
    "FEE_PCT_PER_SIDE",
    "SLIPPAGE_PCT",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_VARS:
        monkeypatch.delenv(f"SIGNALPILOT_{name}", raising=False)


def S(**kw: object) -> RiskSizingSettings:
    return load_risk_settings(**kw)


def sig(**kw: object) -> NormalizedSignal:
    base: dict[str, object] = {
        "id": "sig1",
        "strategy_id": "1",
        "symbol": "BTC/USDT",
        "side": "long",
        "entry": 100.0,
        "sl": 98.0,
        "status": "open",
    }
    base.update(kw)
    return NormalizedSignal(**base)  # type: ignore[arg-type]


CFG = SizingConfig()


# --- 1. sizing math ---------------------------------------------------------------


def test_long_size_includes_fees_and_slippage_in_stop_distance() -> None:
    r = size_position(sig(account_risk_pct=1.0), equity=EQUITY, config=CFG, settings=S())
    assert r.ok
    # raw 2% + 2*0.1% fees + 0.05% slippage = 2.25%
    assert r.stop_distance_pct == pytest.approx(2.0)
    assert r.effective_stop_distance_pct == pytest.approx(2.25)
    assert r.notional_usdt == pytest.approx(100.0 / 0.0225)
    assert r.notional_usdt is not None
    assert r.quantity == pytest.approx(r.notional_usdt / 100.0)
    # losing the full stop distance + costs on that notional == 1% of equity
    assert r.risk_usdt == pytest.approx(100.0)
    assert r.margin_usdt == pytest.approx(r.notional_usdt)  # leverage 1


def test_short_size_is_symmetric() -> None:
    long_r = size_position(sig(account_risk_pct=1.0), equity=EQUITY, config=CFG, settings=S())
    short_r = size_position(
        sig(side="short", sl=102.0, account_risk_pct=1.0), equity=EQUITY, config=CFG, settings=S()
    )
    assert short_r.ok
    assert short_r.notional_usdt == pytest.approx(long_r.notional_usdt)
    assert short_r.risk_usdt == pytest.approx(100.0)


def test_leverage_changes_margin_only_never_risk() -> None:
    # 0.5% stop -> 0.75% effective -> notional 13,333 > equity: needs leverage for margin
    s = sig(sl=99.5, account_risk_pct=1.0)
    no_lev = size_position(s, equity=EQUITY, config=CFG, settings=S(), leverage=1)
    assert not no_lev.ok and no_lev.reject_reason == "margin_exceeds_equity"
    r3 = size_position(s, equity=EQUITY, config=CFG, settings=S(), leverage=3)
    r10 = size_position(s, equity=EQUITY, config=CFG, settings=S(), leverage=10)
    assert r3.ok and r10.ok
    assert r3.notional_usdt == pytest.approx(r10.notional_usdt)
    assert r3.risk_usdt == pytest.approx(100.0) == pytest.approx(r10.risk_usdt)
    assert r3.notional_usdt is not None and r10.notional_usdt is not None
    assert r3.margin_usdt == pytest.approx(r3.notional_usdt / 3)
    assert r10.margin_usdt == pytest.approx(r10.notional_usdt / 10)


def test_initial_stop_beats_current_stop_after_breakeven_move() -> None:
    # Site already moved sl to entry; sizing must use the stop the trade was taken with.
    s = sig(sl=100.0, initial_sl=98.0, account_risk_pct=1.0)
    r = size_position(s, equity=EQUITY, config=CFG, settings=S())
    assert r.ok and r.stop == 98.0
    assert r.risk_usdt == pytest.approx(100.0)


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"sl": 101.0}, "stop_wrong_side"),
        ({"side": "short", "sl": 99.0}, "stop_wrong_side"),
        ({"sl": 100.0}, "zero_stop_distance"),
        ({"sl": None}, "no_stop"),
        ({"entry": None}, "no_entry"),
        ({"side": None}, "unknown_side"),
    ],
)
def test_unsizable_signals_are_rejected(kw: dict[str, object], reason: str) -> None:
    r = size_position(sig(**kw), equity=EQUITY, config=CFG, settings=S())
    assert not r.ok and r.reject_reason == reason


@pytest.mark.parametrize("equity", [0.0, -5.0, math.nan, math.inf])
def test_invalid_equity_rejected(equity: float) -> None:
    r = size_position(sig(), equity=equity, config=CFG, settings=S())
    assert not r.ok and r.reject_reason == "invalid_equity"


# --- 2. fallbacks + clamp -----------------------------------------------------------


def test_missing_account_risk_uses_default() -> None:
    c = resolve_account_risk_pct(sig(account_risk_pct=None), S())
    assert (c.pct, c.source) == (1.0, "default")


@pytest.mark.parametrize("bad", [0.0, -1.0, math.nan, math.inf])
def test_explicit_invalid_account_risk_is_rejected(bad: float) -> None:
    c = resolve_account_risk_pct(sig(account_risk_pct=bad), S())
    assert c.error == "invalid_account_risk"


def test_default_comes_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_DEFAULT_RISK_PCT", "0.75")
    c = resolve_account_risk_pct(sig(), load_risk_settings())
    assert (c.pct, c.source) == (0.75, "default")


def test_unparseable_payload_value_falls_back_and_stop_distance_is_not_account_risk() -> None:
    n = normalize_signal(
        {
            "id": "x",
            "strategy_id": 7,
            "side": "long",
            "entry": 100,
            "sl": 98,
            "account_risk_pct": "abc",
            "risk_pct": 1.8,
        }
    )
    assert n is not None and n.account_risk_pct is None  # risk_pct (stop dist) ignored
    c = resolve_account_risk_pct(n, S())
    assert c.error == "invalid_account_risk"


def test_normalize_reads_account_risk_and_initial_stop() -> None:
    n = normalize_signal(
        {
            "id": "x",
            "strategy_id": 7,
            "side": "long",
            "entry": 100,
            "sl": 100,
            "account_risk_pct": 0.5,
            "risk_pct": 2.0,
            "market_context": {"initial_sl": 98.0},
        }
    )
    assert n is not None
    assert n.account_risk_pct == 0.5 and n.initial_sl == 98.0


@pytest.mark.parametrize(("val", "expect", "clamped"), [(5.0, 2.0, True), (1.5, 1.5, False)])
def test_clamp_to_min_max(val: float, expect: float, clamped: bool) -> None:
    c = resolve_account_risk_pct(sig(account_risk_pct=val), S())
    assert (c.pct, c.clamped) == (expect, clamped)
    assert c.source == "signal"


def test_signal_below_min_risk_is_rejected_not_bumped() -> None:
    c = resolve_account_risk_pct(sig(account_risk_pct=0.1), S(min_risk_pct=0.25))
    assert c.error == "BELOW_MIN_RISK"
    assert c.pct == pytest.approx(0.1)
    r = size_position(
        sig(account_risk_pct=0.1),
        equity=EQUITY,
        config=CFG,
        settings=S(min_risk_pct=0.25),
    )
    assert not r.ok and r.reject_reason == "BELOW_MIN_RISK"


def test_ui_risk_pct_caps_regardless_of_follow_api() -> None:
    cfg = SizingConfig(risk_pct=0.5)
    settings = S(default_risk_pct=1.0, min_risk_pct=0.25, max_risk_pct=2.0)
    for follow in (False, True):
        r = size_position(
            sig(account_risk_pct=1.5),
            equity=EQUITY,
            config=cfg,
            settings=settings,
            follow_api=follow,
        )
        assert r.ok, r
        assert r.account_risk_pct == pytest.approx(0.5)


def test_min_gt_max_is_a_config_error() -> None:
    with pytest.raises(ConfigError):
        load_risk_settings(min_risk_pct=3.0, max_risk_pct=2.0)


# --- 3. overrides -------------------------------------------------------------------

OVR = "132:0.5,148:0.5,157:0.5,138:1.5,145:1.5,149:1.5,151:1.5,153:1.5"


def test_overrides_take_priority_over_signal_value() -> None:
    st = S(risk_overrides=OVR)
    c = resolve_account_risk_pct(sig(strategy_id="132", account_risk_pct=2.0), st)
    assert (c.pct, c.source) == (0.5, "override")
    c = resolve_account_risk_pct(sig(strategy_id="138", account_risk_pct=0.3), st)
    assert (c.pct, c.source) == (1.5, "override")


def test_strategy_not_in_overrides_uses_signal_value() -> None:
    s = sig(strategy_id="999", account_risk_pct=0.8)
    c = resolve_account_risk_pct(s, S(risk_overrides=OVR))
    assert (c.pct, c.source) == (0.8, "signal")


def test_override_key_is_numeric_normalized_and_still_clamped() -> None:
    st = S(risk_overrides="0132:9")
    c = resolve_account_risk_pct(sig(strategy_id="132"), st)
    assert (c.pct, c.source, c.clamped) == (2.0, "override", True)


def test_overrides_parse_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPILOT_RISK_OVERRIDES", OVR)
    assert load_risk_settings().overrides["153"] == 1.5
    assert len(load_risk_settings().overrides) == 8


@pytest.mark.parametrize(
    "bad", ["132", "132:", ":0.5", "132:abc", "132:0", "132:-1", "1:0.5,1:0.7", "1:nan"]
)
def test_malformed_overrides_fail_fast(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_risk_overrides(bad)
    with pytest.raises(ConfigError):
        load_risk_settings(risk_overrides=bad)


# --- 4. total-risk cap + min size ----------------------------------------------------


def _sizer(**kw: object) -> PositionSizer:
    return PositionSizer(config=CFG, settings=S(**kw))


def test_total_open_risk_cap_blocks_entry_and_logs_reason(caplog: pytest.LogCaptureFixture) -> None:
    p = _sizer()
    for i in range(6):  # 6 x 1% == exactly the 6% cap: allowed
        assert p.plan_entry(sig(id=f"s{i}", account_risk_pct=1.0), equity=EQUITY).ok
    assert p.book.total_open_risk_pct(EQUITY) == pytest.approx(6.0)
    with caplog.at_level(logging.INFO, logger="signalpilot.risk.sizing"):
        r = p.plan_entry(sig(id="s7", account_risk_pct=1.0), equity=EQUITY)
    assert not r.ok and r.reject_reason == "max_total_open_risk"
    assert "s7" not in p.book
    assert "reason=max_total_open_risk" in caplog.text


def test_plan_entry_skip_logs_binding_cap(caplog: pytest.LogCaptureFixture) -> None:
    p = PositionSizer(config=SizingConfig(risk_pct=2.0), settings=S(max_total_open_risk_pct=6.0))
    p.plan_entry(sig(id="a", account_risk_pct=1.0), equity=EQUITY, max_portfolio_risk_pct=2.0)
    with caplog.at_level(logging.WARNING, logger="signalpilot.risk.sizing"):
        blocked = p.plan_entry(
            sig(id="b", account_risk_pct=2.0),
            equity=EQUITY,
            max_portfolio_risk_pct=2.0,
        )
    assert not blocked.ok
    assert "cap_pct=2.00" in caplog.text


def test_cap_uses_configured_value() -> None:
    p = _sizer(max_total_open_risk_pct=1.5)
    assert p.plan_entry(sig(id="a", account_risk_pct=1.0), equity=EQUITY).ok
    blocked = p.plan_entry(sig(id="b", account_risk_pct=1.0), equity=EQUITY)
    assert blocked.reject_reason == "max_total_open_risk"
    assert p.plan_entry(sig(id="c", account_risk_pct=0.5), equity=EQUITY).ok  # 1.5 total


def test_same_signal_is_not_sized_twice() -> None:
    p = _sizer()
    assert p.plan_entry(sig(), equity=EQUITY).ok
    r = p.plan_entry(sig(), equity=EQUITY)
    assert not r.ok and r.reject_reason == "already_open"
    assert p.book.total_open_risk_pct(EQUITY) == pytest.approx(1.0)


def test_step_size_rounds_down_and_reduces_risk_slightly() -> None:
    lim = MarketLimits(amount_step=0.01)
    s = sig(account_risk_pct=1.0)
    r = size_position(s, equity=EQUITY, config=CFG, settings=S(), limits=lim)
    assert r.ok
    assert r.quantity == pytest.approx(44.44)  # 44.4444 -> 44.44, never up
    assert r.quantity is not None and r.risk_usdt is not None
    assert r.risk_usdt < 100.0
    assert r.notional_usdt == pytest.approx(r.quantity * 100.0)


def test_floor_to_step_has_no_float_noise() -> None:
    assert floor_to_step(0.3, 0.1) == pytest.approx(0.3)
    assert floor_to_step(0.29999999, 0.1) == pytest.approx(0.2)
    assert floor_to_step(1.2345, None) == 1.2345


@pytest.mark.parametrize(
    ("limits", "reason"),
    [
        (MarketLimits(min_amount=50.0, amount_step=0.01), "below_min_amount"),
        (MarketLimits(min_cost=5000.0), "below_min_cost"),
        (MarketLimits(amount_step=100.0), "below_min_size"),  # floors to 0
    ],
)
def test_below_exchange_minimum_is_skipped(limits: MarketLimits, reason: str) -> None:
    s = sig(account_risk_pct=1.0)
    r = size_position(s, equity=EQUITY, config=CFG, settings=S(), limits=limits)
    assert not r.ok and r.reject_reason == reason


def test_skipped_entry_does_not_consume_risk_budget() -> None:
    p = _sizer()
    lim = MarketLimits(min_amount=1_000.0)
    assert not p.plan_entry(sig(id="tiny"), equity=EQUITY, limits=lim).ok
    assert p.book.total_open_risk_usdt() == 0.0


def test_max_notional_cap_from_config_lowers_risk() -> None:
    cfg = SizingConfig(max_notional_usdt=1000.0)
    r = size_position(sig(account_risk_pct=1.0), equity=EQUITY, config=cfg, settings=S())
    assert r.ok and r.notional_usdt == pytest.approx(1000.0)
    assert r.risk_usdt == pytest.approx(1000.0 * 0.0225)


# --- 5. partial TPs + breakeven -----------------------------------------------------


def test_partial_closes_are_fractions_of_entry_size() -> None:
    p = _sizer()
    r = p.plan_entry(sig(account_risk_pct=1.0), equity=EQUITY)
    q0 = r.quantity
    assert q0 is not None
    assert p.partial_close("sig1", 0.5) == pytest.approx(q0 * 0.5)
    # second 0.3 is 30% of the ENTRY size, not 30% of what is left
    assert p.partial_close("sig1", 0.3) == pytest.approx(q0 * 0.3)
    pos = p.book.get("sig1")
    assert pos is not None
    assert pos.remaining_qty == pytest.approx(q0 * 0.2)
    assert p.partial_close("sig1", 0.0, final=True) == pytest.approx(q0 * 0.2)
    assert "sig1" not in p.book  # fully closed -> removed


def test_partial_close_respects_step_and_never_exceeds_remaining() -> None:
    p = _sizer()
    lim = MarketLimits(amount_step=0.01)
    r = p.plan_entry(sig(account_risk_pct=1.0), equity=EQUITY, limits=lim)
    assert r.quantity is not None
    taken = p.partial_close("sig1", 0.5, amount_step=0.01)
    assert taken == pytest.approx(floor_to_step(r.quantity * 0.5, 0.01))
    assert p.partial_close("sig1", 5.0, amount_step=0.01) <= r.quantity - taken + 1e-9
    assert p.partial_close("nope", 0.5) == 0.0


def test_open_risk_scales_with_remaining_size_until_breakeven() -> None:
    p = _sizer()
    p.plan_entry(sig(account_risk_pct=1.0), equity=EQUITY)
    p.partial_close("sig1", 0.5)
    assert p.book.total_open_risk_pct(EQUITY) == pytest.approx(0.5)


def test_breakeven_releases_open_risk_for_total_cap(caplog: pytest.LogCaptureFixture) -> None:
    p = _sizer()
    for i in range(6):
        assert p.plan_entry(sig(id=f"s{i}", account_risk_pct=1.0), equity=EQUITY).ok
    blocked = p.plan_entry(sig(id="new", account_risk_pct=1.0), equity=EQUITY)
    assert blocked.reject_reason == "max_total_open_risk"

    with caplog.at_level(logging.INFO, logger="signalpilot.risk.sizing"):
        assert p.mark_breakeven("s0")
    assert "reason=breakeven" in caplog.text
    assert p.book.total_open_risk_pct(EQUITY) == pytest.approx(5.0)
    assert p.plan_entry(sig(id="new", account_risk_pct=1.0), equity=EQUITY).ok  # room again
    assert p.mark_breakeven("unknown") is False


def test_breakeven_trade_stays_open_but_carries_zero_risk() -> None:
    p = _sizer()
    p.plan_entry(sig(account_risk_pct=1.0), equity=EQUITY)
    p.mark_breakeven("sig1")
    pos = p.book.get("sig1")
    assert pos is not None and pos.open_risk_usdt == 0.0 and pos.remaining_qty > 0
    p.partial_close("sig1", 0.5)  # still 0 after a partial
    assert p.book.total_open_risk_usdt() == 0.0


# --- 6. logging ---------------------------------------------------------------------


def test_log_line_has_all_required_fields(caplog: pytest.LogCaptureFixture) -> None:
    p = PositionSizer(config=CFG, settings=S(risk_overrides="132:0.5"), leverage=3)
    with caplog.at_level(logging.INFO, logger="signalpilot.risk.sizing"):
        p.plan_entry(sig(strategy_id="132", account_risk_pct=1.5), equity=EQUITY)
    line = caplog.records[-1].getMessage()
    for token in (
        "strategy_id=132",
        "account_risk_pct=0.5000",
        "source=override",
        "stop_distance_pct=2.0000",
        "qty=",
        "notional=",
        "margin=",
        "leverage=3",
    ):
        assert token in line, (token, line)


# --- 7. paper/dry-run identical, paper stays default ----------------------------------


def test_paper_remains_default_and_sizing_is_mode_independent(tmp_path: Path) -> None:
    assert AppConfig().mode == Mode.paper
    from signalpilot.storage import db as storage

    class _StubAdapter:
        def fetch_balance_quote(self, quote: str = "USDT") -> float:
            return EQUITY

    res = {}
    for mode in (Mode.paper, Mode.testnet, Mode.live):
        conn = storage.connect(tmp_path / f"risk_{mode.value}.db")
        storage.init_schema(conn)
        mgr = ExecutionManager(AppConfig(mode=mode), _StubAdapter(), conn)
        r = mgr.plan_entry(sig(account_risk_pct=1.0), equity=EQUITY)
        res[mode] = (r.ok, r.quantity, r.notional_usdt, r.margin_usdt, r.risk_usdt)
        assert mgr.state.value == "stopped"  # planning never starts the manager / places orders
        conn.close()
    assert res[Mode.paper] == res[Mode.testnet] == res[Mode.live]
    assert res[Mode.paper][0] is True


def test_default_settings_match_spec() -> None:
    s = load_risk_settings()
    assert (s.default_risk_pct, s.min_risk_pct, s.max_risk_pct) == (1.0, 0.25, 2.0)
    assert s.max_total_open_risk_pct == 6.0
    assert s.fee_pct_per_side == 0.1 and s.slippage_pct == 0.05
    assert s.overrides == {}


# --- follow_api: API risk + sizing.risk_pct ceiling + position_notional_pct cap ---


def test_follow_api_missing_api_risk_clamps_default_to_sizing_cap() -> None:
    cfg = SizingConfig(risk_pct=0.5)
    c = resolve_account_risk_pct(sig(), S(default_risk_pct=1.0), follow_api=True, sizing=cfg)
    assert (c.pct, c.source, c.clamped) == (0.5, "default", True)


def test_follow_api_position_notional_pct_caps_notional_down() -> None:
    # 1% account risk, 2% stop → notional ~50% of equity before cap.
    s = sig(account_risk_pct=1.0, position_notional_pct=10.0)
    uncapped = size_position(s, equity=EQUITY, config=CFG, settings=S(), follow_api=True)
    assert uncapped.ok
    assert uncapped.notional_usdt is not None
    assert uncapped.notional_usdt <= EQUITY * 0.10 + 1e-6


def test_follow_api_loose_position_notional_does_not_size_up() -> None:
    s = sig(account_risk_pct=0.5, position_notional_pct=90.0)
    with_cap = size_position(s, equity=EQUITY, config=CFG, settings=S(), follow_api=True)
    without = size_position(
        s.model_copy(update={"position_notional_pct": None}),
        equity=EQUITY,
        config=CFG,
        settings=S(),
        follow_api=True,
    )
    assert with_cap.ok and without.ok
    assert with_cap.notional_usdt == pytest.approx(without.notional_usdt)


def test_follow_api_inconsistent_frac_pct_yields_no_inflated_risk() -> None:
    raw = normalize_signal(
        {
            "id": "bad",
            "side": "long",
            "entry": 100,
            "sl": 98,
            "account_risk_pct": 5.0,
            "account_risk_frac": 0.04,
            "status": "open",
        }
    )
    assert raw is not None and raw.account_risk_pct is None
    cfg = SizingConfig(risk_pct=0.5)
    c = resolve_account_risk_pct(raw, S(), follow_api=True, sizing=cfg)
    assert c.error == "account_risk_pct_frac_conflict"


# --- JSON null account risk is undeclared (MTB /ext/signals sends nulls) ----------


_NULL_RISK_SPELLINGS = (
    {"account_risk_pct": None, "account_risk_frac": None},
    {"accountRiskPct": None, "accountRiskFrac": None},
    {"account_risk_pct": None, "accountRiskFrac": None},
    {"accountRiskPct": None, "account_risk_frac": None},
)


def _normalized_risk_payload(**risk_fields: object) -> NormalizedSignal:
    payload: dict[str, object] = {
        "id": "null-risk",
        "side": "long",
        "entry": 100.0,
        "sl": 98.0,
        "status": "open",
    }
    payload.update(risk_fields)
    n = normalize_signal(payload)
    assert n is not None
    return n


@pytest.mark.parametrize("follow_api", [False, True])
@pytest.mark.parametrize("risk_fields", _NULL_RISK_SPELLINGS)
def test_null_account_risk_keys_use_default(
    follow_api: bool, risk_fields: dict[str, object]
) -> None:
    n = _normalized_risk_payload(**risk_fields)
    assert n.account_risk_pct is None and n.account_risk_frac is None
    c = resolve_account_risk_pct(n, S(), follow_api=follow_api)
    assert c.error is None
    assert (c.pct, c.source) == (1.0, "default")


@pytest.mark.parametrize("follow_api", [False, True])
def test_null_account_risk_default_is_still_clamped(follow_api: bool) -> None:
    n = _normalized_risk_payload(account_risk_pct=None, account_risk_frac=None)
    settings = S(default_risk_pct=1.0, max_risk_pct=0.5, hard_max_risk_pct=0.5)
    sizing = SizingConfig(risk_pct=0.5) if follow_api else None
    c = resolve_account_risk_pct(n, settings, follow_api=follow_api, sizing=sizing)
    assert c.error is None
    assert (c.pct, c.source, c.clamped) == (0.5, "default", True)


@pytest.mark.parametrize("follow_api", [False, True])
@pytest.mark.parametrize(
    "risk_fields",
    [
        {"account_risk_pct": None, "account_risk_frac": 0.005},
        {"accountRiskPct": None, "accountRiskFrac": 0.005},
        {"account_risk_pct": 0.5, "account_risk_frac": None},
        {"accountRiskPct": 0.5, "accountRiskFrac": None},
        {"account_risk_pct": None, "accountRiskFrac": 0.005},
        {"accountRiskPct": 0.5, "account_risk_frac": None},
    ],
)
def test_null_one_risk_field_uses_the_valid_other(
    follow_api: bool, risk_fields: dict[str, object]
) -> None:
    n = _normalized_risk_payload(**risk_fields)
    c = resolve_account_risk_pct(n, S(), follow_api=follow_api)
    assert c.error is None
    assert c.source == "signal"
    assert c.pct == pytest.approx(0.5)


@pytest.mark.parametrize("follow_api", [False, True])
@pytest.mark.parametrize(
    ("risk_fields", "error"),
    [
        ({"account_risk_pct": 0}, "invalid_account_risk"),
        ({"account_risk_pct": 0.0}, "invalid_account_risk"),
        ({"accountRiskPct": 0}, "invalid_account_risk"),
        ({"account_risk_frac": 0}, "invalid_account_risk"),
        ({"account_risk_pct": -1.0}, "invalid_account_risk"),
        ({"accountRiskPct": -0.5}, "invalid_account_risk"),
        ({"account_risk_frac": -0.01}, "invalid_account_risk"),
        ({"account_risk_pct": math.nan}, "invalid_account_risk"),
        ({"account_risk_pct": math.inf}, "invalid_account_risk"),
        ({"accountRiskPct": math.nan}, "invalid_account_risk"),
        ({"account_risk_frac": math.inf}, "invalid_account_risk"),
        ({"account_risk_pct": "abc"}, "invalid_account_risk"),
        ({"accountRiskPct": "nope"}, "invalid_account_risk"),
        ({"account_risk_frac": "bad"}, "invalid_account_risk"),
        ({"account_risk_pct": ""}, "invalid_account_risk"),
        ({"accountRiskPct": ""}, "invalid_account_risk"),
        ({"account_risk_frac": ""}, "invalid_account_risk"),
        ({"account_risk_pct": 0.5, "account_risk_frac": 0.004}, "account_risk_pct_frac_conflict"),
        ({"accountRiskPct": 0.5, "accountRiskFrac": 0.004}, "account_risk_pct_frac_conflict"),
    ],
)
def test_explicit_invalid_raw_account_risk_still_rejected(
    follow_api: bool, risk_fields: dict[str, object], error: str
) -> None:
    n = _normalized_risk_payload(**risk_fields)
    c = resolve_account_risk_pct(n, S(), follow_api=follow_api)
    assert c.error == error


def test_ext_payload_null_account_risk_resolves_to_default() -> None:
    n = normalize_signal(
        {
            "id": "ext-null-risk",
            "strategy_id": None,
            "side": "short",
            "entry": 90.6,
            "sl": 91.95,
            "tps": [{"id": "tp1", "price": 87.0, "portion": 1.0}],
            "account_risk_pct": None,
            "account_risk_frac": None,
            "risk_pct": 1.49,
            "status": "open",
        }
    )
    assert n is not None
    assert n.strategy_id is None
    assert n.side == "short"
    assert n.account_risk_pct is None and n.account_risk_frac is None
    assert n.risk_pct == pytest.approx(1.49)
    for follow_api in (False, True):
        c = resolve_account_risk_pct(n, S(), follow_api=follow_api)
        assert c.error is None
        assert (c.pct, c.source) == (1.0, "default")
