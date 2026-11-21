"""MyTraderBot client/docs gaps: updated_since query + partial status."""

from __future__ import annotations

import httpx
import respx

from signalpilot.signals.client import MtbClient
from signalpilot.signals.models import normalize_signal


@respx.mock
def test_list_signals_passes_updated_since() -> None:
    route = respx.get("https://mytraderbot.online/api/v1/ext/signals").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    client = MtbClient(api_key="mtb_live_x", rate_limit_per_minute=50)
    client.list_signals(updated_since="2026-01-01T00:00:00Z")
    assert "updated_since" in str(route.calls.last.request.url)
    client.close()


def test_partial_status_normalized() -> None:
    sig = normalize_signal(
        {
            "id": "p1",
            "status": "partial",
            "side": "long",
            "symbol": "BTCUSDT",
            "remaining_size": 0.5,
            "tp_hits": 1,
            "realized_r": 0.4,
        }
    )
    assert sig is not None
    assert sig.status == "partial"
    assert sig.site_stats is not None
    assert sig.site_stats.get("remaining_size") == 0.5
