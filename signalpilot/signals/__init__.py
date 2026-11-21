"""MyTraderBot signal client, models, and metadata-only filters."""

from signalpilot.signals.client import MtbAuthError, MtbClient, MtbClientError, MtbRateLimitError
from signalpilot.signals.events import SignalEvent
from signalpilot.signals.filters import FilterResult, apply_filters
from signalpilot.signals.models import NormalizedSignal, SignalListPage, normalize_signal

__all__ = [
    "FilterResult",
    "MtbAuthError",
    "MtbClient",
    "MtbClientError",
    "MtbRateLimitError",
    "NormalizedSignal",
    "SignalEvent",
    "SignalListPage",
    "apply_filters",
    "normalize_signal",
]
