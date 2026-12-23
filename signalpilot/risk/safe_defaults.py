"""Fail-closed portfolio risk caps.

Missing keys get these defaults. Config may only tighten them. Loosening past
the safe ceilings requires ``risk.allow_unsafe_override: true`` and logs a
loud WARNING on every start.
"""

from __future__ import annotations

import logging
import shutil
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

# Safe ceilings (max) / floors (min pause). Users may only tighten without override.
SAFE_MAX_CONCURRENT_POSITIONS = 5
SAFE_MAX_POSITIONS_PER_STRATEGY = 2
SAFE_MAX_ENTRIES_PER_HOUR = 2
SAFE_MAX_CORRELATED_ALTS = 2
SAFE_RISK_PCT = 1.0
SAFE_MAX_STOP_DISTANCE_PCT = 6.0
SAFE_MAX_STOP_DISTANCE_PCT_USDT_SWAP = 15.0
SAFE_DAILY_LOSS_LIMIT_PCT = 3.0
SAFE_MAX_DRAWDOWN_PCT = 10.0
SAFE_LOSING_STREAK_LIMIT = 3
SAFE_LOSING_STREAK_PAUSE_HOURS = 12.0
SAFE_STRATEGY_DENY = ("154",)


def _as_dict(raw: dict[str, Any] | None, key: str) -> dict[str, Any]:
    section = (raw or {}).get(key)
    if isinstance(section, dict):
        return section
    return {}


def allow_unsafe_override(raw: dict[str, Any] | None) -> bool:
    risk = _as_dict(raw, "risk")
    return bool(risk.get("allow_unsafe_override", False))


def _norm_id(value: object) -> str:
    text = str(value).strip()
    try:
        return str(int(text))
    except ValueError:
        return text


def _ensure_deny_154(deny: Any) -> list[str]:
    items: list[str] = []
    if isinstance(deny, list):
        items = [str(x).strip() for x in deny if str(x).strip()]
    normalized = {_norm_id(x) for x in items}
    for required in SAFE_STRATEGY_DENY:
        if required not in normalized:
            items.append(required)
            normalized.add(required)
    return items


def _clamp_max(current: Any, ceiling: float | int, *, as_int: bool = False) -> int | float:
    try:
        value = float(current)
    except (TypeError, ValueError):
        return int(ceiling) if as_int else float(ceiling)
    if value > float(ceiling):
        return int(ceiling) if as_int else float(ceiling)
    return int(value) if as_int else value


def _clamp_min(current: Any, floor: float) -> float:
    try:
        value = float(current)
    except (TypeError, ValueError):
        return float(floor)
    if value < float(floor):
        return float(floor)
    return value


def _ids_include_154(deny: Any) -> bool:
    if not isinstance(deny, list):
        return False
    return "154" in {_norm_id(x) for x in deny if str(x).strip()}


def apply_safe_risk_defaults(
    raw: dict[str, Any],
    *,
    path: Path | None = None,
    write: bool = True,
    clamp_loose: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    """Inject missing safe keys and optionally clamp dangerous values.

    Returns ``(mutated_raw, change_descriptions)``. When ``write`` and ``path``
    are set and anything changed, backs up the original file then rewrites YAML.
    Never touches ``.env``.

    ``clamp_loose`` should be true for on-disk startup configs. Programmatic
    ``overrides=`` (tests/tools) typically set ``clamp_loose=False`` so fixtures
    can widen caps when needed; missing keys are still filled.
    """
    out = deepcopy(raw) if raw else {}
    changes: list[str] = []
    unsafe = allow_unsafe_override(out)
    # Override only matters when we would otherwise clamp.
    respect_override = unsafe and clamp_loose

    risk = dict(_as_dict(out, "risk"))
    sizing = dict(_as_dict(out, "sizing"))
    signals = dict(_as_dict(out, "signals"))
    safety = dict(_as_dict(out, "safety"))

    def note(msg: str) -> None:
        changes.append(msg)

    # --- strategy deny -------------------------------------------------------
    before_deny = list(signals.get("strategy_deny") or [])
    after_deny = _ensure_deny_154(before_deny)
    if "strategy_deny" not in signals:
        signals["strategy_deny"] = list(SAFE_STRATEGY_DENY)
        note(f"signals.strategy_deny: <missing> -> {list(SAFE_STRATEGY_DENY)!r}")
    elif after_deny != before_deny:
        if respect_override and not _ids_include_154(before_deny):
            note(
                "WARNING: strategy_deny missing 154 but "
                "risk.allow_unsafe_override=true — left unchanged"
            )
        elif clamp_loose and not respect_override:
            signals["strategy_deny"] = after_deny
            note(f"signals.strategy_deny: {before_deny!r} -> {after_deny!r}")

    # --- risk numeric ceilings (stricter = lower) ----------------------------
    clamps: list[tuple[str, dict[str, Any], str, float | int, bool]] = [
        ("max_concurrent_positions", risk, "risk", SAFE_MAX_CONCURRENT_POSITIONS, True),
        ("max_positions_per_strategy", risk, "risk", SAFE_MAX_POSITIONS_PER_STRATEGY, True),
        ("max_entries_per_hour", risk, "risk", SAFE_MAX_ENTRIES_PER_HOUR, True),
        ("max_correlated_alts", risk, "risk", SAFE_MAX_CORRELATED_ALTS, True),
        ("daily_loss_limit_pct", risk, "risk", SAFE_DAILY_LOSS_LIMIT_PCT, False),
        ("max_drawdown_pct", risk, "risk", SAFE_MAX_DRAWDOWN_PCT, False),
        ("max_stop_distance_pct", risk, "risk", SAFE_MAX_STOP_DISTANCE_PCT, False),
        (
            "max_stop_distance_pct_usdt_swap",
            risk,
            "risk",
            SAFE_MAX_STOP_DISTANCE_PCT_USDT_SWAP,
            False,
        ),
        ("losing_streak_limit", risk, "risk", SAFE_LOSING_STREAK_LIMIT, True),
        ("risk_pct", sizing, "sizing", SAFE_RISK_PCT, False),
        ("stop_distance_max_pct", safety, "safety", SAFE_MAX_STOP_DISTANCE_PCT, False),
        (
            "stop_distance_max_pct_usdt_swap",
            safety,
            "safety",
            SAFE_MAX_STOP_DISTANCE_PCT_USDT_SWAP,
            False,
        ),
    ]

    for key, section, section_name, ceiling, as_int in clamps:
        before = section.get(key, None)
        # Missing key → inject safe default (always, even with override — override
        # only permits *looser-than-safe* values that are explicitly set).
        if before is None:
            section[key] = int(ceiling) if as_int else float(ceiling)
            note(f"{section_name}.{key}: <missing> -> {section[key]!r}")
            continue
        if not clamp_loose:
            continue
        clamped = _clamp_max(before, ceiling, as_int=as_int)
        try:
            looser = float(before) > float(ceiling)
        except (TypeError, ValueError):
            looser = True
        if looser:
            if respect_override:
                note(
                    f"WARNING: {section_name}.{key}={before!r} exceeds safe cap "
                    f"{ceiling!r} but allow_unsafe_override=true — left unchanged"
                )
            else:
                section[key] = clamped
                note(f"{section_name}.{key}: {before!r} -> {clamped!r}")

    # losing streak pause: stricter = longer
    before_pause = risk.get("losing_streak_pause_hours", None)
    if before_pause is None:
        risk["losing_streak_pause_hours"] = SAFE_LOSING_STREAK_PAUSE_HOURS
        note(
            f"risk.losing_streak_pause_hours: <missing> -> {SAFE_LOSING_STREAK_PAUSE_HOURS!r}"
        )
    elif clamp_loose:
        clamped_pause = _clamp_min(before_pause, SAFE_LOSING_STREAK_PAUSE_HOURS)
        if float(clamped_pause) != float(before_pause):
            if respect_override:
                note(
                    f"WARNING: risk.losing_streak_pause_hours={before_pause!r} below safe "
                    f"floor {SAFE_LOSING_STREAK_PAUSE_HOURS!r} but allow_unsafe_override=true"
                )
            else:
                risk["losing_streak_pause_hours"] = clamped_pause
                note(
                    f"risk.losing_streak_pause_hours: {before_pause!r} -> {clamped_pause!r}"
                )

    if "mode" not in sizing:
        sizing["mode"] = "risk_pct"

    # Never silently expand risk. REDUCE_TO_FIT stays off unless explicitly set.
    if "reduce_to_fit" not in risk:
        risk["reduce_to_fit"] = False
        note("risk.reduce_to_fit: <missing> -> False")
    elif bool(risk.get("reduce_to_fit")) and str(out.get("mode") or "paper").lower() == "live":
        risk["reduce_to_fit"] = False
        risk["requires_review"] = True
        note("risk.reduce_to_fit: live mode cannot enable REDUCE_TO_FIT -> False")

    if "hard_max_risk_pct" not in risk:
        # Inherit the existing per-trade ceiling; never raise it. sizing.risk_pct
        # is the default request, not the user hard ceiling.
        inherited = None
        try:
            val = float(risk["max_risk_pct"]) if risk.get("max_risk_pct") is not None else None
        except (TypeError, ValueError):
            val = None
        if val is not None and val > 0:
            inherited = val
        if inherited is None:
            inherited = 2.0
        risk["hard_max_risk_pct"] = inherited
        note(f"risk.hard_max_risk_pct: <missing> -> {inherited!r}")
    elif clamp_loose:
        try:
            hard_now = float(risk["hard_max_risk_pct"])
        except (TypeError, ValueError):
            hard_now = float(SAFE_RISK_PCT)
            risk["hard_max_risk_pct"] = hard_now
            note(f"risk.hard_max_risk_pct: malformed -> {hard_now!r}")
        # Tightening only: if sizing.risk_pct is stricter, keep hard ceiling as-is
        # (user ceiling). Never raise hard_max to match a looser sizing.risk_pct.

    from signalpilot.risk.settings import detect_legacy_risk_conflict, migrate_risk_settings_diff

    probe = {"mode": out.get("mode"), "risk": risk, "sizing": sizing}
    conflicts = detect_legacy_risk_conflict(probe)
    if conflicts:
        risk["requires_review"] = True
        note("risk.requires_review: legacy conflict -> True (" + ",".join(conflicts) + ")")
    diff = migrate_risk_settings_diff(
        {"config_version": risk.get("config_version", 1), **{k: risk.get(k) for k in risk}},
        {"config_version": risk.get("config_version", 1), **{k: risk.get(k) for k in risk}},
    )
    if diff.get("expands_risk"):
        risk["requires_review"] = True
        note("risk.requires_review: migration would expand risk")

    out["risk"] = risk
    out["sizing"] = sizing
    out["signals"] = signals
    out["safety"] = safety

    # Persist only real clamps / injections (skip pure WARNING lines).
    persisted = [c for c in changes if not c.startswith("WARNING:")]
    if write and path is not None and path.is_file() and persisted:
        stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.bak.{stamp}")
        shutil.copy2(path, backup)
        logger.warning(
            "Risk config migration: backed up %s -> %s; applied: %s",
            path,
            backup,
            "; ".join(persisted),
        )
        path.write_text(
            yaml.safe_dump(out, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    elif persisted:
        logger.warning("Risk config migration (in-memory): %s", "; ".join(persisted))

    if unsafe and clamp_loose:
        logger.warning(
            "RISK UNSAFE OVERRIDE ENABLED: risk.allow_unsafe_override=true — "
            "safe portfolio caps may be looser than factory defaults. "
            "Use only when you intentionally accept higher risk."
        )

    return out, changes


def describe_risk_guards_active(cfg: Any) -> str:
    """Startup / GUI summary of effective fail-closed guards."""
    risk = cfg.risk
    signals = cfg.signals
    sizing = cfg.sizing
    safety = cfg.safety
    deny = list(getattr(signals, "strategy_deny", []) or [])
    override = bool(getattr(risk, "allow_unsafe_override", False))
    lines = [
        "Risk guards ACTIVE",
        f"  strategy_deny={deny}",
        f"  max_concurrent_positions={risk.max_concurrent_positions}",
        f"  max_positions_per_strategy={risk.max_positions_per_strategy}",
        f"  max_entries_per_hour={risk.max_entries_per_hour}",
        f"  max_correlated_alts={risk.max_correlated_alts}",
        f"  risk_pct={sizing.risk_pct}",
        f"  max_stop_distance_pct={risk.max_stop_distance_pct} "
        f"(safety={safety.stop_distance_max_pct}; "
        f"usdt_swap={risk.max_stop_distance_pct_usdt_swap}/"
        f"{safety.stop_distance_max_pct_usdt_swap})",
        f"  daily_loss_limit_pct={risk.daily_loss_limit_pct}",
        f"  max_drawdown_pct={risk.max_drawdown_pct}",
        f"  losing_streak={risk.losing_streak_limit}/{risk.losing_streak_pause_hours:g}h",
        f"  follow_api={bool(signals.follow_api)} (strategy+portfolio guards still bind)",
        f"  allow_unsafe_override={override}",
    ]
    return "\n".join(lines)


def risk_guards_panel(cfg: Any) -> dict[str, Any]:
    """Structured panel for the dashboard risk page."""
    return {
        "title": "Risk guards ACTIVE",
        "strategy_deny": list(cfg.signals.strategy_deny or []),
        "max_concurrent_positions": cfg.risk.max_concurrent_positions,
        "max_positions_per_strategy": cfg.risk.max_positions_per_strategy,
        "max_entries_per_hour": cfg.risk.max_entries_per_hour,
        "max_correlated_alts": cfg.risk.max_correlated_alts,
        "risk_pct": cfg.sizing.risk_pct,
        "max_stop_distance_pct": cfg.risk.max_stop_distance_pct,
        "daily_loss_limit_pct": cfg.risk.daily_loss_limit_pct,
        "max_drawdown_pct": cfg.risk.max_drawdown_pct,
        "losing_streak_limit": cfg.risk.losing_streak_limit,
        "losing_streak_pause_hours": cfg.risk.losing_streak_pause_hours,
        "follow_api": bool(cfg.signals.follow_api),
        "allow_unsafe_override": bool(getattr(cfg.risk, "allow_unsafe_override", False)),
        "summary": describe_risk_guards_active(cfg),
    }
