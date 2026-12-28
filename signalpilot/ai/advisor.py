"""Read-only AI-style suggestions (deterministic templates, no order placement)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AiSuggestion:
    evidence: str
    confidence: float
    expected_impact: str
    risk: str
    category: str


def suggest_from_metrics(metrics: dict[str, Any]) -> list[AiSuggestion]:
    """Produce advisory suggestions from execution metrics; never mutates config."""
    out: list[AiSuggestion] = []
    reject_rate = float(metrics.get("order_reject_rate") or 0.0)
    if reject_rate > 0.15:
        out.append(
            AiSuggestion(
                evidence=f"order_reject_rate={reject_rate:.2%}",
                confidence=0.7,
                expected_impact="Review entry slippage and max_age_seconds",
                risk="Does not change live limits without admin",
                category="execution",
            )
        )
    unprot = int(metrics.get("unprotected_positions") or 0)
    if unprot > 0:
        out.append(
            AiSuggestion(
                evidence=f"unprotected_positions={unprot}",
                confidence=0.9,
                expected_impact="Pause new entries until stops confirmed",
                risk="Manual confirmation required",
                category="protection",
            )
        )
    return out
