"""TP plan resolver precedence (MTB legacy_single_tp / active flags / portions)."""

from __future__ import annotations

from signalpilot.execution.tp_plan import resolve_tp_plan
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel


def _sig(
    *,
    mode: str | None = None,
    portions: list[float] | None = None,
    active: list[bool | None] | None = None,
) -> NormalizedSignal:
    prices = [105.0, 110.0, 115.0]
    portions = portions or [1.0, 0.333, 0.333]
    active = active if active is not None else [None, None, None]
    tps = [
        TakeProfitLevel(price=p, portion=po, id=f"tp{i}", active=a)
        for i, (p, po, a) in enumerate(zip(prices, portions, active, strict=True), start=1)
    ]
    raw: dict = {
        "id": "t1",
        "tps": [
            {"id": tp.id, "price": tp.price, "portion": tp.portion, "active": tp.active}
            for tp in tps
        ],
        "status": "open",
    }
    if mode is not None:
        raw["tp_management_mode"] = mode
    return NormalizedSignal(
        id="t1",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        tps=tps,
        status="open",
        tp_management_mode=mode,
        raw=raw,
    )


def test_legacy_single_tp_mode_tp1_100() -> None:
    plan = resolve_tp_plan(_sig(mode="legacy_single_tp"), tp_split="even")
    assert plan.mode == "legacy_single_tp"
    assert plan.single_full_tp is True
    assert plan.prices == [105.0]
    assert plan.portions == [1.0]


def test_mode_absent_production_tp1_100_even_with_even_config() -> None:
    plan = resolve_tp_plan(_sig(mode=None), tp_split="even")
    assert plan.single_full_tp is True
    assert plan.prices == [105.0]
    assert plan.portions == [1.0]


def test_buggy_portions_ignored_for_mode_absent() -> None:
    plan = resolve_tp_plan(_sig(portions=[1.0, 0.333, 0.333]), tp_split="even")
    assert plan.portions == [1.0]


def test_portions_1_0_0_with_active_flags_tp1_only() -> None:
    plan = resolve_tp_plan(
        _sig(
            mode="multi_tp",
            portions=[1.0, 0.0, 0.0],
            active=[True, False, False],
        ),
        tp_split="even",
    )
    assert plan.prices == [105.0]
    assert plan.portions == [1.0]
    assert plan.single_full_tp is True


def test_active_flags_select_legs_sane_portions() -> None:
    plan = resolve_tp_plan(
        _sig(mode="multi", portions=[0.5, 0.5, 0.0], active=[True, True, False]),
        tp_split="even",
    )
    assert plan.mode == "active_flags"
    assert plan.prices == [105.0, 110.0]
    assert plan.portions == [0.5, 0.5]


def test_active_flags_buggy_portions_use_config_split() -> None:
    plan = resolve_tp_plan(
        _sig(mode="multi", portions=[1.0, 0.333, 0.333], active=[True, True, True]),
        tp_split="even",
    )
    assert plan.mode == "active_flags"
    assert len(plan.legs) == 3
    assert all(abs(p - 1.0 / 3) < 1e-9 for p in plan.portions)


def test_non_legacy_sane_payload_portions() -> None:
    plan = resolve_tp_plan(
        _sig(mode="ladder", portions=[0.5, 0.25, 0.25], active=[None, None, None]),
        tp_split="even",
    )
    assert plan.portions == [0.5, 0.25, 0.25]
    assert plan.single_full_tp is False


def test_tp1_only_picks_by_id_when_unordered() -> None:
    """TP1 id may not be first in the payload; still select it (case-insensitive)."""
    tps = [
        TakeProfitLevel(price=115.0, portion=0.333, id="tp3"),
        TakeProfitLevel(price=110.0, portion=0.333, id="tp2"),
        TakeProfitLevel(price=105.0, portion=1.0, id="TP1"),
    ]
    sig = NormalizedSignal(
        id="t1",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        tps=tps,
        status="open",
        tp_management_mode="legacy_single_tp",
        raw={"id": "t1", "status": "open"},
    )
    plan = resolve_tp_plan(sig, tp_split="even")
    assert plan.single_full_tp is True
    assert plan.prices == [105.0]
    assert plan.portions == [1.0]
    assert plan.legs[0].leg_index == 1
    assert plan.legs[0].tp_id == "TP1"


def test_tp1_only_no_ids_picks_nearest_profit() -> None:
    """Without ids, pick the profit-side level nearest entry (not list order)."""
    tps = [
        TakeProfitLevel(price=115.0, portion=None, id=None),
        TakeProfitLevel(price=105.0, portion=None, id=None),
        TakeProfitLevel(price=110.0, portion=None, id=None),
    ]
    sig = NormalizedSignal(
        id="t1",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        tps=tps,
        status="open",
        tp_management_mode=None,
        raw={"id": "t1", "status": "open"},
    )
    plan = resolve_tp_plan(sig, tp_split="even")
    assert plan.single_full_tp is True
    assert plan.prices == [105.0]
    assert plan.portions == [1.0]
    assert plan.legs[0].leg_index == 1
    assert plan.legs[0].tp_id is None
