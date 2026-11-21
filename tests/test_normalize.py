"""Phase 1: tolerant signal normalizer fixtures."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, cast

import pytest

from signalpilot.signals.models import normalize_signal

FIXTURES = Path(__file__).parent / "fixtures" / "signals"


def _load(name: str) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((FIXTURES / name).read_text(encoding="utf-8")))


def test_single_tp() -> None:
    sig = normalize_signal(_load("single_tp.json"))
    assert sig is not None
    assert sig.id == "sig-single-tp-1"
    assert sig.side == "long"
    assert sig.entry == 42000.5
    assert sig.sl == 41000
    assert len(sig.tps) == 1
    assert sig.tps[0].price == 45000
    assert sig.score == 0.82
    assert sig.status == "open"
    assert sig.raw["id"] == "sig-single-tp-1"


def test_multi_tp_aliases() -> None:
    sig = normalize_signal(_load("multi_tp.json"))
    assert sig is not None
    assert sig.id == "sig-multi-tp-2"
    assert sig.strategy_id == "strat-beta"
    assert sig.symbol == "ETHUSDT"
    assert sig.side == "long"  # buy → long
    assert sig.entry == 3200
    assert sig.sl == 3100
    assert len(sig.tps) == 3
    assert sig.tps[0].portion == 0.4
    assert "extra_site_field" in sig.raw


def test_entry_zone_and_numbered_tps() -> None:
    sig = normalize_signal(_load("entry_zone.json"))
    assert sig is not None
    assert sig.id == "sig-zone-3"
    assert sig.side == "short"  # sell → short
    assert sig.entry_zone is not None
    assert sig.entry_zone.low == 140
    assert sig.entry_zone.high == 145
    assert sig.entries == [141, 143]
    assert sig.sl == 150
    assert [tp.price for tp in sig.tps] == [135, 130, 125]
    assert sig.status == "open"  # active → open


def test_missing_optional_fields() -> None:
    sig = normalize_signal(_load("missing_optional.json"))
    assert sig is not None
    assert sig.id == "sig-sparse-4"
    assert sig.symbol == "XRPUSDT"
    assert sig.side is None
    assert sig.sl is None
    assert sig.tps == []
    assert sig.status == "unknown"


def test_extra_fields_and_site_stats() -> None:
    sig = normalize_signal(_load("extra_fields.json"))
    assert sig is not None
    assert sig.id == "sig-extra-5"
    assert sig.entry == 580
    assert sig.sl == 600
    assert len(sig.tps) == 3
    assert sig.score == 7.5
    assert sig.site_stats is not None
    assert sig.site_stats["win_rate"] == 0.55
    assert "undocumented_array" in sig.raw


def test_missing_id_dropped() -> None:
    assert normalize_signal(_load("no_id.json")) is None


def test_non_object_dropped() -> None:
    assert normalize_signal([1, 2, 3]) is None


def test_live_sample_persian_side_and_status() -> None:
    payload = _load("live_sample.json")
    items = payload["items"]
    buy = normalize_signal(items[0])
    sell = normalize_signal(items[1])
    assert buy is not None and sell is not None
    assert buy.side == "long"  # خرید
    assert sell.side == "short"  # فروش
    assert buy.status == "closed"  # باخت + closed_at + SL
    assert sell.status == "closed"  # closed_at + بسته زودهنگام
    assert buy.strategy_id == "65"
    assert buy.timeframe == "15m"
    assert sell.timeframe == "15m"


def test_infer_side_from_sl_vs_entry(caplog: pytest.LogCaptureFixture) -> None:
    raw = {
        "id": "infer-1",
        "entry": 100.0,
        "sl": 105.0,
        "tp1": 90.0,
        "status": "باز",
    }
    with caplog.at_level(logging.WARNING):
        sig = normalize_signal(raw)
    assert sig is not None
    assert sig.side == "short"
    assert "Inferred side=short" in caplog.text
    assert sig.status == "open"


def test_ambiguous_side_when_entry_equals_sl() -> None:
    sig = normalize_signal({"id": "amb-1", "entry": 50.0, "sl": 50.0, "tp1": 55.0})
    assert sig is not None
    assert sig.side is None
