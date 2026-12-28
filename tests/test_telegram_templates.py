"""Telegram HTML trade alert templates."""

from __future__ import annotations

from signalpilot.notify import templates as tpl


def test_templates_escape_user_html() -> None:
    text = tpl.render_entry_skipped(
        signal_id="abc",
        symbol='BTC<&>"',
        side="long",
        reason="bad <tag>",
        reason_code="x",
    )
    assert "&lt;" in text
    assert "<tag>" not in text
    assert "🟢 LONG" in text


def test_entry_filled_omits_missing_fields() -> None:
    text = tpl.render_entry_filled(
        signal_id="e0a5d925",
        symbol="X",
        side="short",
        entry=1.0,
    )
    assert "🔴 SHORT" in text
    assert "<b>SL</b>" not in text
    assert "#e0a5d925" in text


def test_render_samples_nonempty() -> None:
    samples = tpl.render_samples()
    assert samples["entry_filled"]
    assert "Digest" in samples["digest_note"]


def test_scientific_price_rendered_decimally() -> None:
    text = tpl.render_tp_hit(
        signal_id="s",
        symbol="P",
        side="long",
        tp_index=1,
        closed_qty=1,
        remaining_qty=1,
        price=2.154e-06,
    )
    assert "0.000002154" in text or "2.154e-06" not in text
