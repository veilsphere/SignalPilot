"""Regime / emergency line collapsing in Telegram reports."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from signalpilot.notify.telegram_reports import build_report_bundle
from signalpilot.storage import db as storage


def test_regime_lines_collapse_consecutive(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "r.db")
    storage.init_schema(conn)
    for _i in range(5):
        storage.append_state_transition(
            conn,
            entity_type="regime",
            entity_id="global",
            from_state="NORMAL",
            to_state="CAUTION",
            detail="mtb_api.mkt.v2",
        )
    conn.commit()
    bundle = build_report_bundle(
        conn,
        mode="paper",
        bot_running=False,
        process_state="stopped",
        for_digest=False,
    )
    assert "CAUTION (mtb_api.mkt.v2) × 5" in bundle.full_report_text
    conn.close()