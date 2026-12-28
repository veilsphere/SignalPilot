"""Local crypto icon resolver and enriched signal cards."""

from __future__ import annotations

from pathlib import Path

from signalpilot.gui.account_feed import build_signal_cards, format_compact_number
from signalpilot.gui.symbol_icons import GENERIC_SLUG, base_asset, icon_slug, icon_url
from signalpilot.storage import db as storage


def test_base_asset_parses_common_venues() -> None:
    assert base_asset("BTC/USDT") == "btc"
    assert base_asset("ETH-USDT") == "eth"
    assert base_asset("BNBUSDT") == "bnb"
    assert base_asset("BTC/USDT:USDT") == "btc"
    assert base_asset("1000PEPE/USDT") == "pepe"
    assert base_asset(None) is None


def test_icon_slug_uses_vendored_svg_and_generic_fallback() -> None:
    assert icon_slug("BTC/USDT") == "btc"
    assert icon_slug("XBT/USDT") == "btc"
    from signalpilot.gui.symbol_icons import ICONS_DIR

    assert (ICONS_DIR / "btc.svg").is_file()
    # PEPE is not in the vendored upstream set — honest generic fallback.
    assert icon_slug("PEPE/USDT") == GENERIC_SLUG
    assert icon_url("PEPE/USDT") == "/static/icons/crypto/generic.svg"
    assert icon_url(None) == "/static/icons/crypto/generic.svg"
    assert icon_url(".. /etc/passwd") == "/static/icons/crypto/generic.svg"


def test_format_compact_number_does_not_invent_scale() -> None:
    assert format_compact_number(5.0) == "5"
    assert format_compact_number(0.0125) == "0.0125"
    assert format_compact_number(None) is None


def test_build_signal_cards_exposes_real_fields_and_icon(tmp_path: Path) -> None:
    db_path = tmp_path / "sp.db"
    conn = storage.connect(db_path)
    storage.init_schema(conn)
    storage.upsert_processed(
        conn,
        signal_id="sig-eth",
        status="open",
        raw_hash="h1",
        symbol="ETH/USDT",
        side="long",
    )
    payload = (
        '{"id":"sig-eth","symbol":"ETH/USDT","side":"long","status":"open",'
        '"exchange":"kucoin","market_type":"usdt_swap","leverage":5,'
        '"entry":3000.5,"sl":2900,"tps":[{"price":3100},{"price":3200}],'
        '"strategy_name":"Trend","timeframe":"15m","channel":"paper",'
        '"raw":{"id":"sig-eth"}}'
    )
    storage.enqueue_signal(
        conn,
        signal_id="sig-eth",
        idempotency_key="sig-eth:h1",
        payload_json=payload,
    )
    conn.execute(
        "INSERT INTO positions (signal_id, symbol, side, qty, entry_price, status, has_stop, updated_at) "  # noqa: E501
        "VALUES ('sig-eth', 'ETH/USDT', 'long', 0.25, 3001, 'open', 1, '2026-12-01T10:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO orders (client_order_id, signal_id, symbol, side, status, qty, filled, price, "
        "leg, created_at, updated_at) VALUES ('c1', 'sig-eth', 'ETH/USDT', 'buy', 'filled', 0.25, 0.25, "  # noqa: E501
        "3001, 'entry', '2026-12-01T10:00:00+00:00', '2026-12-01T10:00:00+00:00')"
    )
    conn.commit()
    cards = build_signal_cards(conn, limit=10)
    conn.close()
    assert len(cards) == 1
    card = cards[0]
    assert card["symbol"] == "ETH/USDT"
    assert card["side"] == "long"
    assert card["outcome"] == "entered"
    assert card["icon_slug"] == "eth"
    assert card["icon_url"] == "/static/icons/crypto/eth.svg"
    assert card["entry_display"] == "3001"
    assert card["sl_display"] == "2900"
    assert card["tps_display"] == "3100 (100%)"
    assert card["qty_display"] == "0.25"
    assert card["leverage_display"] == "5×"
    assert card["exchange"] == "kucoin"
    assert card["order_status"] == "filled"
    assert card["pos_status"] == "open"
    assert "pnl" not in card
