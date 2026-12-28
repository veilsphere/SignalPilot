"""KuCoin capability flags (UTA/classic, hedge, margin) — UNSUPPORTED when false."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class KuCoinAccountMode(StrEnum):
    classic = "CLASSIC"
    uta = "UTA"
    unknown = "UNKNOWN"


class KuCoinPositionMode(StrEnum):
    one_way = "ONE_WAY"
    hedge = "HEDGE"


@dataclass(frozen=True)
class KuCoinRuntimeCaps:
    account_mode: KuCoinAccountMode = KuCoinAccountMode.unknown
    position_mode: KuCoinPositionMode = KuCoinPositionMode.one_way
    margin_mode: str = "isolated"
    contract_multiplier: float = 1.0
    private_ws: bool = False
    reduce_only: bool = True
    client_oid: bool = True

    def check(self, feature: str) -> str | None:
        """Return None if supported, else UNSUPPORTED:feature."""
        table = {
            "hedge_mode": self.position_mode == KuCoinPositionMode.hedge,
            "uta_unified": self.account_mode == KuCoinAccountMode.uta,
            "private_ws": self.private_ws,
        }
        if feature not in table:
            return f"UNSUPPORTED:{feature}"
        if not table[feature]:
            return f"UNSUPPORTED:{feature}"
        return None
