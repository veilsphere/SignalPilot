"""Seeded fuzz tests for sizing, ticks, lots, and payload strings."""

from __future__ import annotations

import math
import random
import re
from decimal import Decimal

import pytest

from signalpilot.exchange.precision import (
    format_increment,
    increment_from_raw,
    price_snap_mode,
    snap_base_amount,
    snap_to_increment,
)
from signalpilot.execution.scaled_symbol import scale_signal
from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel


@pytest.mark.parametrize("seed", range(5))
def test_fuzz_size_floor_and_notional(seed: int) -> None:
    rng = random.Random(seed + 42_000)
    for _ in range(400):
        step = 10 ** -rng.randint(0, 6)
        lot = step * rng.randint(1, 50)
        price = 10 ** rng.uniform(-8, 4)
        if price <= 0 or not math.isfinite(price):
            continue
        target_notional = rng.uniform(5.0, 500.0)
        raw_qty = target_notional / price
        snapped = snap_base_amount(raw_qty, amount_step=str(step), min_amount=str(lot))
        if not snapped.ok or snapped.amount is None:
            continue
        qty = float(snapped.amount)
        assert qty <= raw_qty + 1e-12
        inc = increment_from_raw(str(step))
        assert inc is not None
        units = Decimal(str(qty)) / inc
        assert units == units.to_integral_value()
        assert qty * price <= target_notional + lot * price + 1e-9


def test_pepe_tiny_price_payload_no_exponent() -> None:
    step = increment_from_raw("1")
    assert step is not None
    price = 3.4711e-06
    tick = increment_from_raw("0.000000001")
    assert tick is not None
    snapped = snap_to_increment(price, tick, mode=price_snap_mode("long", "stop"))
    assert snapped is not None
    text = format_increment(snapped, tick)
    assert "e" not in text.lower()


def test_scaled_1000x_signal_prices() -> None:
    sig = NormalizedSignal(
        id="fuzz1",
        symbol="PEPE/USDT",
        side="long",
        entry=0.000003,
        sl=0.0000028,
        initial_sl=0.0000028,
        tps=[TakeProfitLevel(price=0.0000032)],
        status="open",
        raw={"id": "fuzz1"},
    )
    out = scale_signal(sig, venue_symbol="1000PEPE/USDT", factor=1000.0)
    assert out.entry == pytest.approx(0.003)
    assert out.sl == pytest.approx(0.0028)
    assert out.tps[0].price == pytest.approx(0.0032)
    assert out.symbol == "1000PEPE/USDT"


def test_sl_never_crosses_entry_long() -> None:
    tick = increment_from_raw("0.01")
    assert tick is not None
    entry = 100.0
    intentional = 99.0123
    mode = price_snap_mode("long", "stop")
    snapped = snap_to_increment(intentional, tick, mode=mode)
    assert snapped is not None
    assert float(snapped) <= intentional + 1e-12
    assert float(snapped) < entry


def test_payload_decimal_strings_no_scientific() -> None:
    for raw in ("0.000003", "3.4711e-06", "1000", "0.1"):
        d = Decimal(str(raw))
        step = Decimal("0.000000001")
        s = format_increment(d, step)
        assert not re.search(r"[eE]", s)
