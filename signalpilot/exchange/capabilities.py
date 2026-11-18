"""Per-venue feature flags.

Phase 0: static table of intended venues. Phase 2 merges runtime `exchange.has`
with checked-in YAML overrides (sandbox, reduce_only, attached SL/TP, etc.).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

VenueName = Literal["binance", "bybit", "okx", "bitget", "kucoin", "gate"]

SUPPORTED_VENUES: tuple[VenueName, ...] = (
    "binance",
    "bybit",
    "okx",
    "bitget",
    "kucoin",
    "gate",
)


@dataclass(frozen=True)
class VenueCapabilities:
    venue: VenueName
    sandbox_supported: bool = False
    set_leverage: bool = False
    set_margin_mode: bool = False
    set_position_mode: bool = False
    fetch_positions: bool = False
    reduce_only: bool = False
    attached_sl_tp: bool = False
    native_oco_or_bracket: bool = False
    fetch_api_permissions: bool = False


# Conservative defaults until Phase 2 researches each venue.
DEFAULT_CAPABILITIES: dict[VenueName, VenueCapabilities] = {
    name: VenueCapabilities(venue=name) for name in SUPPORTED_VENUES
}


def get_capabilities(venue: VenueName) -> VenueCapabilities:
    return DEFAULT_CAPABILITIES[venue]
