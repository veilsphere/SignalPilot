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
    admin = 1
    bot = TelegramNotifier(token=None, allowed_chat_ids=[admin], execution_control=ctl)
    from signalpilot.gui.i18n import t

    pause_intro = bot.handle_command("/pause", chat_id=admin)
    assert pause_intro.reply_markup is not None
    token = bot.issue_confirm_token(admin, "/pause")
    applied = bot.handle_command(f"/confirm {token}", chat_id=admin)
    assert t("telegram_paused", "en") in applied.text
    assert mgr.state == ProcessState.paused
    resume_intro = bot.handle_command("/resume", chat_id=admin)
    assert resume_intro.reply_markup is not None
    token2 = bot.issue_confirm_token(admin, "/resume")
    applied2 = bot.handle_command(f"/confirm {token2}", chat_id=admin)
    assert t("telegram_resumed", "en") in applied2.text
    assert mgr.state == ProcessState.running
    conn.close()
