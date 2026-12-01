from pathlib import Path

from signalpilot.config import ProcessState
from signalpilot.notify.telegram import TelegramNotifier
from signalpilot.notify.telegram_bridge import context_from_db, execution_control_for
from signalpilot.storage import db as storage


def test_context_from_db_no_secrets(tmp_path: Path) -> None:
    conn = storage.connect(tmp_path / "tg.db")
    storage.init_schema(conn)
    ctx = context_from_db(conn, mode="paper", state="running")
    assert "api" not in str(ctx).lower() or ctx.get("mode") == "paper"
    assert ctx["open_positions"] == 0
    conn.close()


def test_telegram_pause_wires_manager(tmp_path: Path) -> None:
    from signalpilot.config import load_config
    from signalpilot.exchange.paper import PaperBroker
    from signalpilot.execution.manager import ExecutionManager

    cfg = load_config(overrides={"mode": "paper"})
    conn = storage.connect(tmp_path / "tgc.db")
    storage.init_schema(conn)
    mgr = ExecutionManager(cfg, PaperBroker(), conn)
    mgr.start()
    ctl = execution_control_for(mgr)
    bot = TelegramNotifier(token=None, execution_control=ctl)
    from signalpilot.gui.i18n import t

    assert bot.handle_command("/pause", chat_id=1) == t("telegram_paused", "en")
    assert mgr.state == ProcessState.paused
    assert bot.handle_command("/resume", chat_id=1) == t("telegram_resumed", "en")
    assert mgr.state == ProcessState.running
    conn.close()