"""Phase 1: poller dedupe, events, inferred closes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import respx

from signalpilot.config import AppConfig, SignalsFilterConfig
from signalpilot.signals.client import MtbClient
from signalpilot.signals.events import SignalEvent
from signalpilot.signals.poller import SignalPoller
from signalpilot.storage import db as storage


def _client() -> MtbClient:
    return MtbClient(
        base_url="https://mytraderbot.online/api/v1",
        api_key="mtb_live_test",
        rate_limit_per_minute=50,
    )


def _open_payload(*ids: str) -> dict[str, Any]:
    items = []
    for sid in ids:
        items.append(
            {
                "id": sid,
                "symbol": "BTCUSDT",
                "side": "long",
                "entry": 100,
                "sl": 90,
                "tp": 110,
                "status": "open",
                "score": 0.9,
            }
        )
    return {"items": items}


@respx.mock
def test_poll_once_opened_and_dedupe(tmp_path: Path) -> None:
    respx.get("https://mytraderbot.online/api/v1/ext/signals").mock(
        return_value=httpx.Response(200, json=_open_payload("a"))
    )
    events: list[SignalEvent] = []
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    cfg = AppConfig(signals=SignalsFilterConfig(require_sl=True, require_at_least_one_tp=True))
    client = _client()
    poller = SignalPoller(client, conn, cfg, on_event=events.append, refresh_truncated=False)

    first = poller.poll_once()
    assert [e.kind for e in first] == ["SignalOpened"]
    second = poller.poll_once()
    assert second == []

    client.close()
    conn.close()


@respx.mock
def test_skip_reason_and_no_retry_until_payload_changes(tmp_path: Path) -> None:
    payload = {
        "items": [
            {
                "id": "skip1",
                "symbol": "ETHUSDT",
                "side": "long",
                "entry": 1,
                # missing sl/tp → filtered
                "status": "open",
            }
        ]
    }
    respx.get("https://mytraderbot.online/api/v1/ext/signals").mock(
        return_value=httpx.Response(200, json=payload)
    )
    events: list[SignalEvent] = []
    conn = storage.connect(tmp_path / "t.db")
    cfg = SignalsFilterConfig(require_sl=True, require_at_least_one_tp=True)
    client = _client()
    poller = SignalPoller(client, conn, cfg, on_event=events.append, refresh_truncated=False)

    first = poller.poll_once()
    assert first[0].kind == "SignalSkipped"
    assert first[0].reason == "missing_sl"
    events.clear()
    second = poller.poll_once()
    assert second == []

    client.close()
    conn.close()


@respx.mock
def test_missing_held_signal_verified_via_get(tmp_path: Path) -> None:
    """Absence from the open list never infers a close; held rows use GET-by-id."""
    list_route = respx.get("https://mytraderbot.online/api/v1/ext/signals")
    list_route.side_effect = [
        httpx.Response(200, json=_open_payload("keep", "gone")),
        httpx.Response(200, json=_open_payload("keep")),
    ]
    get_route = respx.get("https://mytraderbot.online/api/v1/ext/signals/gone").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "gone",
                "symbol": "BTCUSDT",
                "side": "long",
                "entry": 100,
                "sl": 90,
                "tp": 110,
                "status": "closed",
                "close_reason": "tp1",
            },
        )
    )
    events: list[SignalEvent] = []
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    # Held: open position for the id that will disappear from the open list.
    storage.upsert_position(
        conn,
        signal_id="gone",
        symbol="BTC/USDT",
        side="long",
        qty=1.0,
        entry_price=100.0,
        status="open",
        has_stop=True,
    )
    cfg = SignalsFilterConfig(
        require_sl=True,
        require_at_least_one_tp=True,
        infer_close_when_missing=True,
    )
    client = _client()
    poller = SignalPoller(client, conn, cfg, on_event=events.append, refresh_truncated=False)

    poller.poll_once()
    events.clear()
    batch = poller.poll_once()
    assert not any(e.kind == "SignalDisappearedFromOpenList" for e in batch)
    assert get_route.called
    assert any(e.kind == "SignalClosed" and e.signal.id == "gone" for e in batch)

    client.close()
    conn.close()


@respx.mock
def test_refresh_truncated_detail(tmp_path: Path) -> None:
    respx.get("https://mytraderbot.online/api/v1/ext/signals").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "trunc",
                        "symbol": "BTCUSDT",
                        "side": "long",
                        "status": "open",
                        # missing sl/tps → truncated
                    }
                ]
            },
        )
    )
    respx.get("https://mytraderbot.online/api/v1/ext/signals/trunc").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "trunc",
                "symbol": "BTCUSDT",
                "side": "long",
                "sl": 90,
                "tp": 110,
                "status": "open",
            },
        )
    )
    events: list[SignalEvent] = []
    conn = storage.connect(tmp_path / "t.db")
    # require_sl true — after refresh should accept
    cfg = SignalsFilterConfig(require_sl=True, require_at_least_one_tp=True)
    client = _client()
    poller = SignalPoller(client, conn, cfg, on_event=events.append, refresh_truncated=True)
    batch = poller.poll_once()
    assert batch[0].kind == "SignalOpened"
    assert batch[0].signal.sl == 90
    assert batch[0].signal.tps

    client.close()
    conn.close()
