"""Phase 1: metadata-only filters (absent fields ⇒ gate not applied)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from signalpilot.config import Mode, SignalsFilterConfig
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel


def _sig(**kwargs: Any) -> NormalizedSignal:
    base: dict[str, Any] = {
        "id": "s1",
        "symbol": "BTCUSDT",
        "side": "long",
        "sl": 100.0,
        "tps": [TakeProfitLevel(price=120.0)],
        "status": "open",
        "raw": {"id": "s1"},
    }
    base.update(kwargs)
    return NormalizedSignal(**base)


def test_default_accept() -> None:
    cfg = SignalsFilterConfig()
    assert apply_filters(_sig(), cfg).accepted is True


def test_require_sl() -> None:
    cfg = SignalsFilterConfig(require_sl=True)
    result = apply_filters(_sig(sl=None), cfg)
    assert result.accepted is False
    assert result.reason == "missing_sl"


def test_require_tp() -> None:
    cfg = SignalsFilterConfig(require_at_least_one_tp=True)
    result = apply_filters(_sig(tps=[]), cfg)
    assert result.accepted is False
    assert result.reason == "missing_tp"


def test_strategy_allow_deny() -> None:
    allow = SignalsFilterConfig(strategy_allow=["a"])
    assert apply_filters(_sig(strategy_id="b"), allow).reason == "strategy_not_allowed"
    deny = SignalsFilterConfig(strategy_deny=["a"])
    assert apply_filters(_sig(strategy_id="a"), deny).reason == "strategy_denied"


def test_symbol_and_side() -> None:
    cfg = SignalsFilterConfig(symbol_allow=["ETHUSDT"], side_allow=["long"])
    assert apply_filters(_sig(symbol="BTCUSDT"), cfg).reason == "symbol_not_allowed"
    assert apply_filters(_sig(symbol="ETHUSDT", side="short"), cfg).reason == "side_not_allowed"


def test_min_score_absent_not_applied() -> None:
    cfg = SignalsFilterConfig(min_score=0.9)
    # score missing ⇒ do not filter
    assert apply_filters(_sig(score=None), cfg).accepted is True
    assert apply_filters(_sig(score=0.5), cfg).reason == "score_below_min"
    assert apply_filters(_sig(score=0.95), cfg).accepted is True


def test_site_stats_absent_not_applied() -> None:
    cfg = SignalsFilterConfig(
        min_site_win_rate=0.6,
        min_site_trades=50,
        min_site_profit_factor=1.5,
    )
    assert apply_filters(_sig(site_stats=None), cfg).accepted is True
    low = apply_filters(
        _sig(site_stats={"win_rate": 0.4, "closed_trades": 10, "profit_factor": 1.0}),
        cfg,
    )
    assert low.accepted is False


def test_max_age() -> None:
    cfg = SignalsFilterConfig(max_age_seconds=300)
    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    fresh = _sig(created_at=now - timedelta(seconds=60))
    stale = _sig(created_at=now - timedelta(seconds=400))
    assert apply_filters(fresh, cfg, now=now).accepted is True
    assert apply_filters(stale, cfg, now=now).reason == "too_old"
    # missing created_at ⇒ age filter not applied
    assert apply_filters(_sig(created_at=None), cfg, now=now).accepted is True


def test_strategy_ids_allowlist() -> None:
    cfg = SignalsFilterConfig(strategy_ids=["65", "17"])
    assert apply_filters(_sig(strategy_id="65"), cfg).accepted is True
    assert apply_filters(_sig(strategy_id="99"), cfg).reason == "strategy_id_not_allowed"
    # empty allowlist ⇒ all
    assert apply_filters(_sig(strategy_id="99"), SignalsFilterConfig()).accepted is True


def test_require_known_side() -> None:
    cfg = SignalsFilterConfig(require_known_side=True)
    assert apply_filters(_sig(side=None), cfg).reason == "side_unknown"
    assert apply_filters(_sig(side="long"), cfg).accepted is True


def test_drop_paper_or_inactive() -> None:
    cfg = SignalsFilterConfig(drop_paper_or_inactive=True)
    paper = _sig(raw={"id": "s1", "source": "paper_scan"})
    inactive = _sig(raw={"id": "s1", "source": "library_signal_inactive"})
    active = _sig(raw={"id": "s1", "source": "library_signal_active"})
    # Default operator mode is live — paper-channel site rows are dropped.
    assert apply_filters(paper, cfg).reason == "paper_or_inactive"
    assert apply_filters(inactive, cfg).reason == "paper_or_inactive"
    assert apply_filters(active, cfg).accepted is True


def test_paper_operator_accepts_paper_channel() -> None:
    cfg = SignalsFilterConfig(drop_paper_or_inactive=True)
    paper = _sig(channel="paper", raw={"id": "s1", "channel": "paper"})
    assert apply_filters(paper, cfg, operator_mode=Mode.paper).accepted is True


def test_paper_operator_accepts_paper_source() -> None:
    cfg = SignalsFilterConfig(drop_paper_or_inactive=True)
    paper = _sig(raw={"id": "s1", "source": "paper_scan"})
    assert apply_filters(paper, cfg, operator_mode=Mode.paper).accepted is True


def test_live_still_drops_paper_channel() -> None:
    cfg = SignalsFilterConfig(drop_paper_or_inactive=True)
    paper = _sig(channel="paper", raw={"id": "s1", "channel": "paper"})
    assert apply_filters(paper, cfg, operator_mode=Mode.live).reason == "paper_or_inactive"
    assert apply_filters(paper, cfg, operator_mode=Mode.testnet).reason == "paper_or_inactive"


def test_inactive_dropped_in_paper_mode() -> None:
    cfg = SignalsFilterConfig(drop_paper_or_inactive=True)
    inactive = _sig(raw={"id": "s1", "source": "library_signal_inactive"})
    assert apply_filters(inactive, cfg, operator_mode=Mode.paper).reason == "paper_or_inactive"
