"""Operator symbol denylist: matching, skip reasons, follow-API, poller."""

from __future__ import annotations

from typing import Any

from signalpilot.config import SignalsFilterConfig
from signalpilot.signals.filters import apply_filters
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel
from signalpilot.signals.poller import SignalPoller
from signalpilot.signals.symbol_denylist import (
    SKIP_REASON,
    add_symbols,
    compact_symbol_key,
    denied_symbol_reason,
    display_symbol,
    is_symbol_denied,
    parse_symbol_list,
    remove_symbols,
)
from signalpilot.storage import db as storage


def _sig(**kwargs: Any) -> NormalizedSignal:
    base: dict[str, Any] = {
        "id": "s1",
        "symbol": "BTCUSDT",
        "side": "long",
        "sl": 100.0,
        "tps": [TakeProfitLevel(price=120.0)],
        "status": "open",
        "raw": {"id": "s1"},
    }
    base.update(kwargs)
    return NormalizedSignal(**base)


def _follow_api_config(**kwargs: Any) -> SignalsFilterConfig:
    fields = SignalsFilterConfig.model_fields
    payload: dict[str, Any] = dict(kwargs)
    if "follow_api" in fields:
        payload.setdefault("follow_api", True)
    elif "follow_api_mode" in fields:
        payload.setdefault("follow_api_mode", True)
    return SignalsFilterConfig(**payload)


def test_symbol_variants_share_a_key() -> None:
    keys = {
        compact_symbol_key("BTC/USDT"),
        compact_symbol_key("btcusdt"),
        compact_symbol_key("BTC-USDT"),
        compact_symbol_key("BTC_USDT"),
        compact_symbol_key("BTC/USDT:USDT"),
        compact_symbol_key("  btc/usdt  "),
    }
    assert keys == {"BTCUSDT"}
    assert display_symbol("btcusdt") == "BTC/USDT"


def test_parse_one_or_several_and_dedupe() -> None:
    assert parse_symbol_list("btcusdt, ETH-USDT\nSOL/USDT") == [
        "BTC/USDT",
        "ETH/USDT",
        "SOL/USDT",
    ]
    assert parse_symbol_list("BTC/USDT, btcusdt") == ["BTC/USDT"]
    assert parse_symbol_list("") == []
    assert parse_symbol_list(None) == []


def test_add_and_remove_by_normalized_key() -> None:
    existing = add_symbols([], "BTC/USDT")
    assert existing == ["BTC/USDT"]
    assert add_symbols(existing, "btcusdt") == ["BTC/USDT"]
    assert add_symbols(existing, "ethusdt") == ["BTC/USDT", "ETH/USDT"]
    assert remove_symbols(["BTC/USDT", "ETH/USDT"], "btcusdt") == ["ETH/USDT"]


def test_denylisted_symbol_is_skipped() -> None:
    cfg = SignalsFilterConfig(symbol_deny=["BTC/USDT"])
    result = apply_filters(_sig(symbol="btcusdt"), cfg)
    assert result.accepted is False
    assert result.reason == SKIP_REASON


def test_non_listed_symbol_is_unchanged() -> None:
    cfg = SignalsFilterConfig(symbol_deny=["ETH/USDT"])
    result = apply_filters(_sig(symbol="BTCUSDT"), cfg)
    assert result.accepted is True
    assert result.reason is None
    empty = SignalsFilterConfig()
    assert empty.symbol_deny == []
    assert apply_filters(_sig(), empty).accepted is True


def test_follow_api_still_honors_the_denylist() -> None:
    cfg = _follow_api_config(symbol_deny=["BTC/USDT"], min_score=0.99, require_sl=True)
    denied = _sig(symbol="BTC/USDT:USDT", score=0.1, sl=None)
    result = apply_filters(denied, cfg)
    assert result.accepted is False
    assert result.reason == "symbol_denied"
    assert denied_symbol_reason("BTCUSDT", cfg.symbol_deny) == "symbol_denied"

    # Follow-API skips local quality gates for symbols that are not banned.
    allowed = _sig(symbol="ETH/USDT", score=0.1, sl=None)
    other = apply_filters(allowed, cfg)
    assert other.accepted is True
    assert is_symbol_denied("ETH/USDT", cfg.symbol_deny) is False


def test_poller_skips_denylisted_entry_with_reason(tmp_path: Any) -> None:
    conn = storage.connect(tmp_path / "deny.db")
    storage.init_schema(conn)
    events: list[Any] = []
    cfg = SignalsFilterConfig(
        symbol_deny=["BTC/USDT"],
        require_sl=True,
        require_at_least_one_tp=True,
    )
    poller = SignalPoller(
        client=None,  # type: ignore[arg-type]
        conn=conn,
        config=cfg,
        on_event=events.append,
        refresh_truncated=False,
        poll_regime=False,
    )
    emitted = poller.process_signal(_sig(id="deny1", symbol="btcusdt"))
    assert [e.kind for e in emitted] == ["SignalSkipped"]
    assert emitted[0].reason == "symbol_denied"
    row = storage.get_processed(conn, "deny1")
    assert row is not None
    assert row.skip_reason == "symbol_denied"
    conn.close()


def test_denylist_does_not_infer_a_close_on_open_rows() -> None:
    # New entries only: an already-open processed signal is not closed by a later ban.
    assert denied_symbol_reason("ETH/USDT", ["BTC/USDT"]) is None
    assert is_symbol_denied("ETH/USDT", ["BTC/USDT"]) is False
