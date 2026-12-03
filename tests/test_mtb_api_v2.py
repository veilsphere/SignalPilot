"""MyTraderBot subscriber API v2: pagination, inclusive sync, status, webhooks, 429."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import respx

from signalpilot.config import SignalsFilterConfig
from signalpilot.signals.client import MtbClient, MtbRateLimitError
from signalpilot.signals.models import normalize_signal, parse_signal_list_payload
from signalpilot.signals.poller import SignalPoller
from signalpilot.signals.webhook import parse_webhook_body, verify_mtb_signature
from signalpilot.storage import db as storage

FIXTURES = Path(__file__).parent / "fixtures"
OPENAPI_FIXTURE = FIXTURES / "mtb_openapi_ext_signals_v2.json"
CANONICAL = FIXTURES / "signals" / "canonical_v2.json"
LIVE_SAMPLE_V3 = FIXTURES / "mtb_live_sample_v3.json"
BASE = "https://mytraderbot.online/api/v1"


def _client(**kwargs: Any) -> MtbClient:
    opts: dict[str, Any] = {
        "base_url": BASE,
        "api_key": "mtb_live_test",
        "rate_limit_per_minute": 60,
    }
    opts.update(kwargs)
    return MtbClient(**opts)


def test_openapi_fixture_documents_cursor_contract() -> None:
    data = cast(dict[str, Any], json.loads(OPENAPI_FIXTURE.read_text(encoding="utf-8")))
    assert data["info"]["version"] == "2.0.0"
    params = {
        p["name"]: p
        for p in data["paths"]["/api/v1/ext/signals"]["get"]["parameters"]
    }
    assert params["limit"]["schema"]["maximum"] == 200
    assert "inclusive" in params["updated_since"]["description"].lower()
    assert "partial" in params["only_open"]["description"].lower()
    assert "legacy" in params["format"]["description"].lower()
    assert "cursor" in params
    example = data["docs_canonical_signal_example"]
    assert example["channel"] == "live"
    assert example["account_risk_pct"] == 0.75
    assert example["risk_pct"] == 1.79
    assert {tp["id"] for tp in example["tps"]} == {"tp1", "tp2", "tp3"}


def test_canonical_v2_normalize() -> None:
    raw = cast(dict[str, Any], json.loads(CANONICAL.read_text(encoding="utf-8")))
    sig = normalize_signal(raw)
    assert sig is not None
    assert sig.id == "sig_abc123"
    assert sig.strategy_id == "91"
    assert sig.strategy_name == "demo_rsi"
    assert sig.market_type == "spot"
    assert sig.channel == "live"
    assert sig.initial_sl == 63100.0
    assert sig.account_risk_pct == 0.75
    assert sig.account_risk_frac == 0.0075
    assert sig.risk_pct == 1.79
    assert sig.position_notional_pct == 41.899
    assert sig.initial_margin_pct is None
    assert sig.rank == 80
    assert sig.planned_rr == 1.35
    assert sig.risk_level == "medium"
    assert len(sig.tps) == 3
    assert sig.tps[0].id == "tp1"
    assert sig.tps[0].portion == 0.33
    assert sig.tps[0].hit_at is None


def test_live_sample_v3_normalize_legacy_single_tp_and_be_fields() -> None:
    raw = cast(dict[str, Any], json.loads(LIVE_SAMPLE_V3.read_text(encoding="utf-8")))
    assert raw.get("note")  # scrubbed metadata must not break the mapper
    payload = {k: v for k, v in raw.items() if k != "note"}
    sig = normalize_signal(payload)
    assert sig is not None
    assert sig.id == "c7e91a2f"
    assert sig.symbol == "ETC/USDT"
    assert sig.side == "short"
    assert sig.status == "closed"
    assert sig.close_reason == "tp1"
    assert sig.tp_management_mode == "legacy_single_tp"
    assert sig.initial_sl == pytest.approx(15.120375)
    assert sig.sl == pytest.approx(15.120375)
    assert sig.sl_updated_at is None
    assert sig.stop_moved_to_be is False
    assert [tp.active for tp in sig.tps] == [True, False, False]
    assert [tp.portion for tp in sig.tps] == [1.0, 0.0, 0.0]
    assert sig.tps[0].hit_at is not None
    assert sig.tps[1].hit_at is None


def test_account_risk_frac_pct_conversion_and_fail_closed() -> None:
    only_frac = normalize_signal(
        {"id": "f1", "side": "long", "account_risk_frac": 0.0075, "status": "open"}
    )
    assert only_frac is not None
    assert only_frac.account_risk_pct == 0.75
    assert only_frac.account_risk_frac == 0.0075

    only_pct = normalize_signal(
        {"id": "f2", "side": "long", "account_risk_pct": 0.5, "status": "open"}
    )
    assert only_pct is not None
    assert only_pct.account_risk_pct == 0.5
    assert only_pct.account_risk_frac == 0.005

    disagree = normalize_signal(
        {
            "id": "f3",
            "side": "long",
            "account_risk_pct": 0.75,
            "account_risk_frac": 0.01,
            "status": "open",
        }
    )
    assert disagree is not None
    assert disagree.account_risk_pct is None
    assert disagree.account_risk_frac is None

    unit_error = normalize_signal(
        {"id": "f4", "side": "long", "account_risk_frac": 0.75, "status": "open"}
    )
    assert unit_error is not None
    assert unit_error.account_risk_frac is None
    assert unit_error.account_risk_pct is None

    # Invalid frac (percentage points in the frac field) must not drop a valid pct.
    typo_frac = normalize_signal(
        {
            "id": "f5",
            "side": "long",
            "account_risk_pct": 0.75,
            "account_risk_frac": 0.75,
            "status": "open",
        }
    )
    assert typo_frac is not None
    assert typo_frac.account_risk_pct == 0.75
    assert typo_frac.account_risk_frac == 0.0075

    large_pct = normalize_signal(
        {"id": "f6", "side": "long", "account_risk_pct": 15.0, "status": "open"}
    )
    assert large_pct is not None
    assert large_pct.account_risk_pct == 15.0
    assert large_pct.account_risk_frac == 0.15


def test_rank_parse_not_from_score() -> None:
    missing = normalize_signal({"id": "r0", "side": "long", "score": 50, "status": "open"})
    assert missing is not None
    assert missing.rank is None
    zero = normalize_signal({"id": "r1", "side": "long", "rank": 0, "status": "open"})
    assert zero is not None and zero.rank == 0
    ok = normalize_signal({"id": "r2", "side": "long", "rank": 80.0, "status": "open"})
    assert ok is not None and ok.rank == 80
    bad = normalize_signal({"id": "r3", "side": "long", "rank": 101, "status": "open"})
    assert bad is not None and bad.rank is None


def test_sort_signals_for_processing_rank_priority() -> None:
    from signalpilot.signals.models import NormalizedSignal, sort_signals_for_processing

    low = NormalizedSignal(id="a", status="open", rank=10, raw={"id": "a"})
    high = NormalizedSignal(id="b", status="open", rank=90, raw={"id": "b"})
    none = NormalizedSignal(id="c", status="open", rank=None, raw={"id": "c"})
    closed = NormalizedSignal(id="d", status="closed", rank=5, raw={"id": "d"})
    ordered = sort_signals_for_processing([low, none, high, closed])
    assert [s.id for s in ordered] == ["d", "b", "a", "c"]


def test_closed_at_status_consistency() -> None:
    closed = normalize_signal(
        {
            "id": "c1",
            "status": "open",
            "closed_at": "2026-11-21T12:00:00+00:00",
            "side": "long",
        }
    )
    assert closed is not None
    assert closed.status == "closed"
    assert closed.closed_at is not None

    cancelled = normalize_signal(
        {
            "id": "c2",
            "status": "cancelled",
            "closed_at": "2026-11-21T12:00:00+00:00",
            "side": "long",
        }
    )
    assert cancelled is not None
    assert cancelled.status == "cancelled"


def test_parse_v2_page_and_legacy_envelope() -> None:
    page = parse_signal_list_payload(
        {
            "items": [{"id": "a", "side": "long", "status": "open"}],
            "next_cursor": "cur_1",
            "has_more": True,
            "server_time": "2026-11-21T10:00:00+00:00",
        }
    )
    assert page.has_more is True
    assert page.next_cursor == "cur_1"
    assert page.server_time == "2026-11-21T10:00:00+00:00"
    assert len(page.items) == 1

    legacy = parse_signal_list_payload(
        {"ok": True, "items": [{"id": "b", "side": "short"}], "total": 1}
    )
    assert legacy.has_more is False
    assert legacy.next_cursor is None
    assert len(legacy.items) == 1


@respx.mock
def test_cursor_pagination_client() -> None:
    route = respx.get(f"{BASE}/ext/signals")
    route.side_effect = [
        httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "1",
                        "side": "long",
                        "status": "open",
                        "sl": 1,
                        "tps": [{"price": 2}],
                    }
                ],
                "next_cursor": "page2",
                "has_more": True,
                "server_time": "2026-11-21T10:00:00+00:00",
            },
        ),
        httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "2",
                        "side": "long",
                        "status": "partial",
                        "sl": 1,
                        "tps": [{"price": 2}],
                    }
                ],
                "next_cursor": None,
                "has_more": False,
                "server_time": "2026-11-21T10:00:01+00:00",
            },
        ),
    ]
    client = _client()
    pages = client.iter_signal_pages(only_open=True, limit=1)
    assert len(pages) == 2
    assert [p.items[0].id for p in pages] == ["1", "2"]
    assert pages[0].has_more is True
    assert pages[1].has_more is False
    urls = [str(c.request.url) for c in route.calls]
    assert "cursor=page2" in urls[1]
    assert "limit=1" in urls[0]
    client.close()


@respx.mock
def test_limit_clamped_to_200() -> None:
    route = respx.get(f"{BASE}/ext/signals").mock(
        return_value=httpx.Response(
            200, json={"items": [], "has_more": False, "server_time": "t"}
        )
    )
    client = _client()
    client.list_signals_page(limit=999)
    assert "limit=200" in str(route.calls.last.request.url)
    client.close()


@respx.mock
def test_format_legacy_param() -> None:
    route = respx.get(f"{BASE}/ext/signals").mock(
        return_value=httpx.Response(200, json={"ok": True, "items": [], "total": 0})
    )
    client = _client()
    page = client.list_signals_page(response_format="legacy")
    assert "format=legacy" in str(route.calls.last.request.url)
    assert page.has_more is False
    client.close()


@respx.mock
def test_poller_never_infers_close_while_has_more(tmp_path: Path) -> None:
    route = respx.get(f"{BASE}/ext/signals")
    # Incomplete first cycle: has_more true without usable next page completion.
    route.side_effect = [
        httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "keep",
                        "symbol": "BTC/USDT",
                        "side": "long",
                        "entry": 100,
                        "sl": 90,
                        "tps": [{"id": "tp1", "price": 110}],
                        "status": "open",
                    }
                ],
                "next_cursor": None,
                "has_more": True,
                "server_time": "2026-11-21T10:00:00+00:00",
            },
        ),
    ]
    # Seed prior open id that is missing from this incomplete page.
    conn = storage.connect(tmp_path / "t.db")
    storage.init_schema(conn)
    storage.upsert_processed(
        conn, signal_id="gone", status="open", raw_hash="x", skip_reason=None
    )
    cfg = SignalsFilterConfig(
        require_sl=True,
        require_at_least_one_tp=True,
        infer_close_when_missing=True,
        max_age_seconds=0,
    )
    events: list[Any] = []
    client = _client()
    poller = SignalPoller(
        client, conn, cfg, on_event=events.append, refresh_truncated=False, incremental=False
    )
    batch = poller.poll_once()
    assert not any(e.kind == "SignalDisappearedFromOpenList" for e in batch)
    client.close()
    conn.close()


@respx.mock
def test_inclusive_updated_since_dedupe(tmp_path: Path) -> None:
    """Boundary row at watermark may reappear; hash dedupe suppresses re-emit."""
    payload = {
        "items": [
            {
                "id": "same",
                "symbol": "BTC/USDT",
                "side": "long",
                "entry": 100,
                "sl": 90,
                "tps": [{"id": "tp1", "price": 110, "portion": 1.0}],
                "status": "open",
                "channel": "live",
                "updated_at": "2026-11-21T10:00:00+00:00",
            }
        ],
        "has_more": False,
        "server_time": "2026-11-21T10:00:00+00:00",
    }
    route = respx.get(f"{BASE}/ext/signals")
    route.side_effect = [
        httpx.Response(200, json=payload),
        httpx.Response(200, json=payload),  # inclusive re-delivery
    ]
    conn = storage.connect(tmp_path / "t.db")
    cfg = SignalsFilterConfig(
        require_sl=True,
        require_at_least_one_tp=True,
        max_age_seconds=0,
        infer_close_when_missing=False,
    )
    client = _client()
    poller = SignalPoller(
        client, conn, cfg, refresh_truncated=False, incremental=True
    )
    first = poller.poll_once()
    assert [e.kind for e in first] == ["SignalOpened"]
    # Watermark is max(updated_at) minus 2 minutes overlap.
    assert poller.updated_since_watermark == "2026-11-21T09:58:00+00:00"
    second = poller.poll_once()
    assert second == []
    # Second request must pass updated_since (inclusive watermark).
    assert "updated_since=" in str(route.calls[1].request.url)
    client.close()
    conn.close()


def _sign(secret: str, body: bytes, ts: int) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode() + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={digest}"


def test_webhook_signature_valid_tampered_expired() -> None:
    secret = "whsec_v2"
    body = json.dumps(
        {
            "event_id": "evt_1",
            "event": "signal.created",
            "occurred_at": "2026-11-21T10:00:00+00:00",
            "data": {
                "id": "w1",
                "side": "long",
                "status": "open",
                "channel": "live",
                "sl": 1,
                "tps": [{"id": "tp1", "price": 2}],
            },
        }
    ).encode("utf-8")
    ts = int(time.time())
    header = _sign(secret, body, ts)
    assert verify_mtb_signature(
        raw_body=body, header_value=header, signing_secret=secret, now=float(ts)
    )
    # Tampered body
    assert not verify_mtb_signature(
        raw_body=body + b" ",
        header_value=header,
        signing_secret=secret,
        now=float(ts),
    )
    # Expired (>300s)
    old_ts = ts - 301
    old_header = _sign(secret, body, old_ts)
    assert not verify_mtb_signature(
        raw_body=body,
        header_value=old_header,
        signing_secret=secret,
        now=float(ts),
    )


def test_webhook_event_kinds() -> None:
    for event_name, kind in (
        ("signal.created", "SignalOpened"),
        ("signal.updated", "SignalUpdated"),
        ("signal.target_hit", "SignalTargetHit"),
        ("signal.closed", "SignalClosed"),
        ("signal.cancelled", "SignalCancelled"),
    ):
        raw = json.dumps(
            {
                "event_id": "evt_x",
                "event": event_name,
                "data": {"id": "s1", "status": "open", "side": "long"},
            }
        ).encode()
        events = parse_webhook_body(raw)
        assert events[0].kind == kind
        assert events[0].event_id == "evt_x"


@respx.mock
def test_429_surfaces_retry_after_without_infinite_retry() -> None:
    route = respx.get(f"{BASE}/ext/me")
    route.side_effect = [
        httpx.Response(429, json={"detail": "rate_limited"}, headers={"Retry-After": "0"}),
        httpx.Response(429, json={"detail": "rate_limited"}, headers={"Retry-After": "0"}),
        httpx.Response(429, json={"detail": "rate_limited"}, headers={"Retry-After": "0"}),
        httpx.Response(429, json={"detail": "rate_limited"}, headers={"Retry-After": "0"}),
    ]
    client = _client()
    with pytest.raises(MtbRateLimitError) as excinfo:
        client.get_me()
    assert excinfo.value.retry_after == 0.0
    assert excinfo.value.status_code == 429
    # 1 initial + 3 retries = 4
    assert route.call_count == 4
    client.close()


def test_channel_paper_filter() -> None:
    from signalpilot.config import Mode
    from signalpilot.signals.filters import apply_filters
    from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel

    cfg = SignalsFilterConfig(drop_paper_or_inactive=True)
    paper = NormalizedSignal(
        id="p",
        side="long",
        sl=1.0,
        tps=[TakeProfitLevel(price=2.0)],
        status="open",
        channel="paper",
        raw={"id": "p", "channel": "paper"},
    )
    live = paper.model_copy(update={"channel": "live", "raw": {"id": "p", "channel": "live"}})
    assert apply_filters(paper, cfg, operator_mode=Mode.live).reason == "site_paper"
    assert apply_filters(paper, cfg, operator_mode=Mode.paper).accepted is True
    assert apply_filters(live, cfg, operator_mode=Mode.live).accepted is True
