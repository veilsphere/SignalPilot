"""Resolve which TP prices/portions to place from an MTB signal payload.

MTB semantics (authoritative):

* ``legacy_single_tp`` / production payloads without ``tp_management_mode``:
  only TP1 closes the position (100%). TP2/TP3 are informational.
* Payload ``portion`` values are often buggy (e.g. 1.0/0.333/0.333) and must
  never be trusted when they do not sum to 1 over the *active* set.
* ``tps[].active`` (when present) selects which legs are actionable.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel


@dataclass(frozen=True)
class ResolvedTp:
    leg_index: int  # 1-based, matches tp1/tp2/…
    price: float
    portion: float
    tp_id: str | None = None


@dataclass(frozen=True)
class TpPlan:
    legs: list[ResolvedTp]
    mode: str  # resolved mode label for logs/tests
    single_full_tp: bool  # True ⇒ no BE move after fill (position flat at TP1)

    @property
    def prices(self) -> list[float]:
        return [leg.price for leg in self.legs]

    @property
    def portions(self) -> list[float]:
        return [leg.portion for leg in self.legs]


def _portions_sane(portions: Sequence[float | None]) -> bool:
    vals: list[float] = []
    for p in portions:
        if p is None:
            return False
        try:
            f = float(p)
        except (TypeError, ValueError):
            return False
        if not (0.0 < f <= 1.0 + 1e-12):
            return False
        vals.append(f)
    if not vals:
        return False
    return abs(sum(vals) - 1.0) <= 1e-6


def _config_portions(n: int, split: str, custom: list[float] | None) -> list[float]:
    if n <= 0:
        return []
    if split == "custom" and custom:
        if abs(sum(custom) - 1.0) <= 1e-9 and len(custom) == n:
            return list(custom)
        return [1.0 / n] * n
    if split == "first_heavy":
        if n == 1:
            return [1.0]
        first = 0.5
        rest = (1.0 - first) / (n - 1)
        return [first] + [rest] * (n - 1)
    # even (and unknown)
    return [1.0 / n] * n


def _tp_profit_distance(side: str, entry: float, tp_px: float) -> float:
    """Distance from entry toward profit (positive when TP is on the correct side)."""
    if side == "long":
        return tp_px - entry
    if side == "short":
        return entry - tp_px
    return 0.0


def _pick_single_tp(
    tps: Sequence[TakeProfitLevel],
    *,
    entry: float | None = None,
    side: str | None = None,
) -> TakeProfitLevel:
    """Prefer id ``tp1``; else nearest profit-side level; else ``tps[0]``."""
    for tp in tps:
        if tp.id is not None and str(tp.id).strip().lower() == "tp1":
            return tp
    side_norm = (side or "").strip().lower() or None
    if entry is not None and side_norm in ("long", "short"):
        best: TakeProfitLevel | None = None
        best_dist = float("inf")
        for tp in tps:
            dist = _tp_profit_distance(side_norm, float(entry), float(tp.price))
            if dist > 0 and dist < best_dist:
                best = tp
                best_dist = dist
        if best is not None:
            return best
    return tps[0]


def _tp1_only(
    tps: Sequence[TakeProfitLevel],
    *,
    entry: float | None = None,
    side: str | None = None,
) -> TpPlan:
    if not tps:
        return TpPlan(legs=[], mode="empty", single_full_tp=True)
    chosen = _pick_single_tp(tps, entry=entry, side=side)
    return TpPlan(
        legs=[
            ResolvedTp(
                leg_index=1,
                price=float(chosen.price),
                portion=1.0,
                tp_id=chosen.id,
            )
        ],
        mode="legacy_single_tp",
        single_full_tp=True,
    )


def _build_legs(
    levels: Sequence[tuple[int, TakeProfitLevel]],
    portions: Sequence[float],
    *,
    mode: str,
) -> TpPlan:
    legs = [
        ResolvedTp(
            leg_index=idx,
            price=float(tp.price),
            portion=float(portion),
            tp_id=tp.id,
        )
        for (idx, tp), portion in zip(levels, portions, strict=False)
        if portion > 0
    ]
    return TpPlan(
        legs=legs,
        mode=mode,
        single_full_tp=len(legs) == 1 and abs(legs[0].portion - 1.0) <= 1e-9,
    )


def resolve_tp_plan(
    signal: NormalizedSignal | None,
    *,
    tp_split: str = "even",
    tp_custom: list[float] | None = None,
    tps: Sequence[TakeProfitLevel] | None = None,
    tp_management_mode: str | None = None,
) -> TpPlan:
    """Resolve actionable TP legs from payload + local config.

    Precedence:
    (a) ``tp_management_mode == 'legacy_single_tp'`` → TP1 @ 100%
    (b) any ``tps[].active`` present → active only; sane payload portions else config
    (c) mode absent (current production) → TP1 @ 100%
    (d) non-legacy mode, no active flags → sane payload portions if sum to 1 else config
    """
    levels = list(tps if tps is not None else (signal.tps if signal is not None else []))
    mode_raw = tp_management_mode
    if mode_raw is None and signal is not None:
        mode_raw = signal.tp_management_mode
    mode = (mode_raw or "").strip().lower() or None
    entry = signal.entry if signal is not None else None
    side = signal.side if signal is not None else None

    if not levels:
        return TpPlan(legs=[], mode=mode or "empty", single_full_tp=True)

    if mode == "legacy_single_tp":
        return _tp1_only(levels, entry=entry, side=side)

    indexed = list(enumerate(levels, start=1))
    any_active_flag = any(tp.active is not None for _, tp in indexed)
    if any_active_flag:
        active = [(i, tp) for i, tp in indexed if tp.active is True]
        if not active:
            return TpPlan(legs=[], mode="active_none", single_full_tp=True)
        payload_portions = [tp.portion for _, tp in active]
        if _portions_sane(payload_portions):
            portions = [float(p) for p in payload_portions]  # type: ignore[arg-type]
        else:
            portions = _config_portions(len(active), tp_split, tp_custom)
        return _build_legs(active, portions, mode="active_flags")

    if mode is None:
        # Current production: MTB closes 100% at TP1; tp2/tp3 informational.
        return _tp1_only(levels, entry=entry, side=side)

    # Non-legacy mode without active flags.
    payload_portions = [tp.portion for tp in levels]
    if _portions_sane(payload_portions):
        portions = [float(p) for p in payload_portions]  # type: ignore[arg-type]
        return _build_legs(indexed, portions, mode=mode)
    portions = _config_portions(len(levels), tp_split, tp_custom)
    return _build_legs(indexed, portions, mode=f"{mode}_config_split")


def resolve_tp_prices_and_split(
    signal: NormalizedSignal,
    *,
    tp_split: str,
    tp_custom: list[float] | None,
) -> tuple[list[float], str, list[float] | None, TpPlan]:
    """Helper for protective placement: prices + effective split/custom for planner."""
    plan = resolve_tp_plan(signal, tp_split=tp_split, tp_custom=tp_custom)
    if not plan.legs:
        return [], tp_split, tp_custom, plan
    if plan.single_full_tp or len(plan.legs) == 1:
        return plan.prices, "custom", [1.0], plan
    return plan.prices, "custom", plan.portions, plan
