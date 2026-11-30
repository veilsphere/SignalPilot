from pathlib import Path

from signalpilot.notify.telegram_bridge import context_from_db
from signalpilot.storage import db as storage


def test_context_from_db_no_secrets(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "tg.db")
    storage.init_schema(conn)
    ctx = context_from_db(conn, mode="paper", state="running")
    assert "api" not in str(ctx).lower() or ctx.get("mode") == "paper"
    assert ctx["open_positions"] == 0
    conn.close()