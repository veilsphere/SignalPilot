"""Portfolio entry guards + Dec 4 k5 (#154) storm replay."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from signalpilot.config import RiskConfig, SafetyConfig, SignalsFilterConfig, load_config
from signalpilot.risk.limits import KillReason, RiskGuard
from signalpilot.risk.portfolio_guards import (
    OpenBookSnapshot,
    PortfolioEntryGuard,
    correlation_cluster,
    replay_dec4_sequence,
    stop_distance_pct,
)
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.storage import db as storage


def _sig(
    sid: str,
    symbol: str,
    *,
    strategy_id: str = "154",
    entry: float = 100.0,
    sl: float = 94.0,
    side: str = "long",
    account_risk_pct: float = 2.0,
    created_at: datetime | None = None,
    **kw: object,
) -> NormalizedSignal:
    raw = {"id": sid, "strategy_id": strategy_id, "symbol": symbol, **kw.pop("raw", {})}  # type: ignore[arg-type]
    return NormalizedSignal(
        id=sid,
        strategy_id=strategy_id,
        strategy_name="k5@1.0.3",
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        entry=entry,
        sl=sl,
        initial_sl=sl,
        account_risk_pct=account_risk_pct,
        tps=[TakeProfitLevel(price=entry * 1.05)],
        status="open",
        created_at=created_at or datetime(2026, 12, 4, 16, 0, tzinfo=UTC),
        raw=raw,
        **kw,  # type: ignore[arg-type]
    )


def test_default_denies_strategy_154() -> None:
    cfg = SignalsFilterConfig()
    assert "154" in cfg.strategy_deny
    assert apply_filters(_sig("a", "CRV/USDT"), cfg).reason == "strategy_denied"


def test_strategy_allowlist_binds_under_follow_api() -> None:
    cfg = SignalsFilterConfig(follow_api=True, strategy_ids=["157"], strategy_deny=[])
    assert (
        apply_filters(_sig("a", "TIA/USDT", strategy_id="154"), cfg).reason
        == "strategy_id_not_allowed"
    )
    assert apply_filters(_sig("b", "TIA/USDT", strategy_id="157"), cfg).accepted is True


def test_mtb_guardian_status_blocks() -> None:
    cfg = SignalsFilterConfig(follow_api=True, strategy_deny=[])
    blocked = _sig("a", "SOL/USDT", strategy_id="157", raw={"guardian_status": "paused"})
    assert apply_filters(blocked, cfg).reason == "mtb_guardian_blocked"


def test_stop_distance_cap() -> None:
    risk = RiskConfig()
    safety = SafetyConfig(stop_distance_max_pct=6.0)
    guard = PortfolioEntryGuard(risk, safety)
    wide = _sig("a", "CRV/USDT", entry=100.0, sl=90.0)  # 10%
    book = OpenBookSnapshot(frozenset(), {}, {})
    ok, reason = guard.check(wide, book=book, equity=1000.0)
    assert ok is False
    assert reason == "stop_distance_too_wide"
    assert stop_distance_pct(wide) == 10.0


def test_stop_distance_cap_usdt_swap_allows_designed_futures_stops() -> None:
    risk = RiskConfig()
    safety = SafetyConfig(stop_distance_max_pct=6.0, stop_distance_max_pct_usdt_swap=15.0)
    guard = PortfolioEntryGuard(risk, safety, exchange_market_type="usdt_swap")
    wide = _sig(
        "a",
        "ARB/USDT",
        entry=100.0,
        sl=88.1,
        market_type="usdt_swap",
    )  # 11.9%
    book = OpenBookSnapshot(frozenset(), {}, {})
    ok, reason = guard.check(wide, book=book, equity=1000.0)
    assert ok is True and reason is None
    too_wide = _sig("b", "ARB/USDT", entry=100.0, sl=84.0, market_type="usdt_swap")  # 16%
    ok2, reason2 = guard.check(too_wide, book=book, equity=1000.0)
    assert ok2 is False and reason2 == "stop_distance_too_wide"


def test_stop_distance_cap_spot_signal_on_swap_exchange_stays_tight() -> None:
    risk = RiskConfig()
    safety = SafetyConfig(stop_distance_max_pct=6.0, stop_distance_max_pct_usdt_swap=15.0)
    guard = PortfolioEntryGuard(risk, safety, exchange_market_type="usdt_swap")
    spot_wide = _sig("a", "CRV/USDT", entry=100.0, sl=90.0, market_type="spot")  # 10%
    book = OpenBookSnapshot(frozenset(), {}, {})
    ok, reason = guard.check(spot_wide, book=book, equity=1000.0)
    assert ok is False and reason == "stop_distance_too_wide"


def test_max_per_strategy_and_entries_per_hour() -> None:
    risk = RiskConfig(
        max_positions_per_strategy=2, max_entries_per_hour=2, max_concurrent_positions=5
    )
    safety = SafetyConfig(stop_distance_max_pct=15.0)
    guard = PortfolioEntryGuard(risk, safety)
    book = OpenBookSnapshot(
        frozenset({"1", "2"}),
        {"1": "154", "2": "154"},
        {"1": "CRV/USDT", "2": "STX/USDT"},
    )
    ok, reason = guard.check(_sig("3", "RUNE/USDT", sl=95.0), book=book, equity=1000.0)
    assert ok is False and reason == "max_positions_per_strategy"

    empty = OpenBookSnapshot(frozenset(), {}, {})
    t0 = datetime(2026, 12, 4, 16, 0, tzinfo=UTC)
    assert guard.check(_sig("a", "CRV/USDT", sl=95.0), book=empty, equity=1000.0, now=t0)[0]
    guard.record_entry(t0)
    assert guard.check(
        _sig("b", "STX/USDT", sl=95.0), book=empty, equity=1000.0, now=t0 + timedelta(minutes=10)
    )[0]
    guard.record_entry(t0 + timedelta(minutes=10))
    ok, reason = guard.check(
        _sig("c", "FIL/USDT", sl=95.0), book=empty, equity=1000.0, now=t0 + timedelta(minutes=20)
    )
    assert ok is False and reason == "max_entries_per_hour"


def test_correlation_cluster_cap() -> None:
    risk = RiskConfig(max_correlated_alts=2, max_positions_per_strategy=5)
    safety = SafetyConfig(stop_distance_max_pct=15.0)
    guard = PortfolioEntryGuard(risk, safety)
    assert correlation_cluster("CRV/USDT") == "defi"
    book = OpenBookSnapshot(
        frozenset({"1", "2"}),
        {"1": "147", "2": "157"},
        {"1": "AAVE/USDT", "2": "UNI/USDT"},
    )
    ok, reason = guard.check(
        _sig("3", "CRV/USDT", strategy_id="138", sl=95.0), book=book, equity=1000.0
    )
    assert ok is False and reason == "max_correlated_alts"


def test_losing_streak_pauses_12h() -> None:
    risk = RiskConfig(losing_streak_limit=3, losing_streak_pause_hours=12.0)
    safety = SafetyConfig(stop_distance_max_pct=15.0)
    guard = PortfolioEntryGuard(risk, safety)
    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    for i in range(3):
        guard.record_close(
            via_sl=True, realized_pnl=-10.0, equity=1000.0, now=t0 + timedelta(minutes=i)
        )
    book = OpenBookSnapshot(frozenset(), {}, {})
    ok, reason = guard.check(
        _sig("x", "SOL/USDT", strategy_id="157", sl=95.0),
        book=book,
        equity=1000.0,
        now=t0 + timedelta(hours=1),
    )
    assert ok is False and reason == "entries_paused"
    ok2, _ = guard.check(
        _sig("y", "SOL/USDT", strategy_id="157", sl=95.0),
        book=book,
        equity=1000.0,
        now=t0 + timedelta(hours=13),
    )
    assert ok2 is True


def test_drawdown_kill_requires_manual_reset(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "dd.db")
    storage.init_schema(conn)
    cfg = load_config(overrides={"risk": {"max_drawdown_pct": 10.0}})
    guard = RiskGuard(conn, cfg.risk, safety=cfg.safety)
    guard.observe_equity(1000.0)
    guard.observe_equity(899.0)  # -10.1%
    assert guard.state.killed is True
    assert guard.state.reason == KillReason.max_drawdown
    ok, reason = guard.can_open_new(open_positions=0, equity=899.0)
    assert ok is False and reason and reason.startswith("killed:")
    guard.reset_kill()
    assert guard.state.killed is False
    assert guard.can_open_new(open_positions=0, equity=899.0)[0] is True
    conn.close()


def _dec4_k5_signals() -> list[NormalizedSignal]:
    """Approximate the Dec 4 live #154 (k5) buy-stop storm from forensics."""
    rows = [
        ("2d938db6", "CRV/USDT", 0.1462, 0.13064, "16:10:00"),
        ("5493c0b2", "STX/USDT", 0.2225, 0.20315, "16:10:02"),
        ("65adb665", "RUNE/USDT", 0.4745, 0.43415, "16:10:19"),
        ("9f38d831", "SKY/USDT", 0.0451, 0.04218, "19:00:13"),
        ("a58b0aaf", "FIL/USDT", 0.4531, 0.40846, "19:08:37"),
        ("fa57f0a4", "IMX/USDT", 0.0813, 0.07528, "20:15:59"),
        ("11a475ef", "ICP/USDT", 1.69, 1.54193, "20:16:02"),
        ("2a09509c", "PYTH/USDT", 0.04151, 0.03722, "22:50:30"),
        ("60ef9cd1", "QNT/USDT", 123.609, 111.84, "22:50:32"),
        ("6305b3d1", "ETHFI/USDT", 0.3965, 0.35104, "22:50:34"),
        ("15439450", "XRP/USDT", 0.72769, 0.64514, "23:11:31"),
        ("97407b9d", "ADA/USDT", 0.1221, 0.10712, "23:11:49"),
        ("ce815ecc", "ATOM/USDT", 0.9475, 0.83260, "23:11:55"),
        ("42ecdd48", "OP/USDT", 0.0641, 0.05567, "23:11:58"),
        ("fd44e7f0", "GRT/USDT", 0.01321, 0.01176, "23:12:26"),
        ("bdba1963", "THETA/USDT", 0.1075, 0.09447, "23:31:44"),
        ("017ecfa8", "ICP/USDT", 1.529, 1.31904, "00:44:00"),  # Dec 5
        ("b2e4caa3", "LDO/USDT", 0.1844, 0.16093, "05:26:09"),
    ]
    out: list[NormalizedSignal] = []
    for sid, sym, entry, sl, hhmmss in rows:
        day = (
            5
            if hhmmss.startswith("0") and int(hhmmss[:2]) < 12 and sid in {"017ecfa8", "b2e4caa3"}
            else 4
        )
        # Dec5 rows use 00:44 / 05:26
        if sid in {"017ecfa8", "b2e4caa3"}:
            day = 5
        h, m, s = (int(x) for x in hhmmss.split(":"))
        when = datetime(2026, 12, day, h, m, s, tzinfo=UTC)
        out.append(
            _sig(
                sid,
                sym,
                strategy_id="154",
                entry=entry,
                sl=sl,
                account_risk_pct=2.0,
                created_at=when,
            )
        )
    return out


def test_dec4_replay_deny_154_opens_none() -> None:
    cfg = SignalsFilterConfig()  # default deny 154
    accepted = [s for s in _dec4_k5_signals() if apply_filters(s, cfg).accepted]
    assert accepted == []


def test_dec4_replay_caps_limit_loss_to_3pct() -> None:
    """Without the deny list, portfolio caps still bound the Dec 4 storm."""
    risk = RiskConfig(
        max_concurrent_positions=5,
        max_positions_per_strategy=2,
        max_entries_per_hour=2,
        max_correlated_alts=2,
        daily_loss_limit_pct=3.0,
        losing_streak_limit=3,
        losing_streak_pause_hours=12.0,
        max_stop_distance_pct=6.0,
    )
    safety = SafetyConfig(stop_distance_max_pct=6.0)
    signals = _dec4_k5_signals()
    # Many #154 stops were >6% — those reject before sizing.
    result = replay_dec4_sequence(
        signals,
        risk=risk,
        safety=safety,
        equity=1100.0,
        entry_times=[s.created_at for s in signals if s.created_at],
    )
    assert 0 <= int(result["accepted_count"]) <= 5
    assert float(result["day_loss_pct"]) <= 3.0 + 1e-6
