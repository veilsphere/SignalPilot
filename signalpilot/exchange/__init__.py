"""Exchange adapter layer (CCXT + paper + native Bitunix)."""

from signalpilot.exchange.adapter import ExchangeAdapter, PrecisionResult
from signalpilot.exchange.capabilities import SUPPORTED_VENUES, VenueCapabilities, get_capabilities
from signalpilot.exchange.factory import create_adapter
from signalpilot.exchange.paper import PaperBroker

__all__ = [
    "ExchangeAdapter",
    "PaperBroker",
    "PrecisionResult",
    "SUPPORTED_VENUES",
    "VenueCapabilities",
    "create_adapter",
    "get_capabilities",
]
