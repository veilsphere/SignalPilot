"""Read-only exposure across named venues (foundation; one process, N configured venues)."""

from __future__ import annotations

from dataclasses import dataclass, field

from signalpilot.risk.portfolio import VenueExposure, aggregate_exposure


@dataclass
class PortfolioRiskRegistry:
    """Sum sqlite position exposure per venue label; does not auto-transfer capital."""

    _exposures: dict[str, VenueExposure] = field(default_factory=dict)

    def refresh(self, conn, *, venue: str, adapter: object | None = None) -> VenueExposure:
        exp = aggregate_exposure(conn, venue=venue, adapter=adapter)
        self._exposures[venue] = exp
        return exp

    def total_notional_usdt(self) -> float:
        return sum(e.total_notional_usdt for e in self._exposures.values())

    def total_unprotected(self) -> int:
        return sum(e.unprotected for e in self._exposures.values())

    def as_dict(self) -> dict[str, dict[str, float | int]]:
        return {
            k: {
                "open_positions": v.open_positions,
                "total_notional_usdt": v.total_notional_usdt,
                "unprotected": v.unprotected,
            }
            for k, v in self._exposures.items()
        }

    def exceeds_notional_cap(self, cap_usdt: float) -> bool:
        if cap_usdt <= 0:
            return False
        return self.total_notional_usdt() > cap_usdt

    def refresh_labels(self, conn, venues: list[str]) -> None:
        """Refresh the same sqlite book under multiple venue labels (no capital transfer)."""
        for venue in venues:
            self.refresh(conn, venue=venue)
