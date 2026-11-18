"""Guardrail: no indicator / backtest / strategy engine modules in Phase 0."""

from __future__ import annotations

from pathlib import Path

FORBIDDEN_NAME_PARTS = (
    "indicator",
    "backtest",
    "backtester",
    "hyperopt",
    "walk_forward",
    "strategy_engine",
    "talib",
    "pandas_ta",
)


def test_no_forbidden_modules() -> None:
    root = Path(__file__).resolve().parents[1] / "signalpilot"
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        name = path.stem.lower()
        rel = str(path.relative_to(root.parent))
        for part in FORBIDDEN_NAME_PARTS:
            if part in name:
                offenders.append(rel)
    assert offenders == []
