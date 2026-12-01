"""Telegram execution control when the GUI owns the worker (no in-process manager)."""

from __future__ import annotations

from pathlib import Path

from signalpilot.config import AppConfig, Mode
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.gui.botctl import BotController
from signalpilot.risk.limits import RiskGuard
from signalpilot.storage import db as storage


class GuiTelegramControl:
    def __init__(
        self,
        *,
        cfg: AppConfig,
        data_dir: Path,
        config_path: Path,
        root: Path,
    ) -> None:
        self._cfg = cfg
        self._data_dir = Path(data_dir)
        self._config_path = Path(config_path)
        self._root = Path(root)

    def bot_running(self) -> bool:
        return BotController(self._data_dir).status().running

    def pause_entries(self) -> bool:
        assert self._cfg.db_path is not None
        conn = storage.connect(self._cfg.db_path)
        try:
            storage.init_schema(conn)
            engine = EmergencyEngine(conn)
            return engine.trigger(
                EmergencyLevel.level_1,
                reason="telegram_pause",
                detail="operator",
                trigger_key="telegram:pause",
            )
        finally:
            conn.close()

    def resume_entries(self) -> bool:
        assert self._cfg.db_path is not None
        conn = storage.connect(self._cfg.db_path)
        try:
            storage.init_schema(conn)
            emerg = storage.load_emergency(conn)
            if int(emerg.level) >= int(EmergencyLevel.level_2):
                return False
            guard = RiskGuard(conn, self._cfg.risk)
            if guard.state.killed:
                return False
            engine = EmergencyEngine(conn)
            if int(engine.level) == int(EmergencyLevel.level_1):
                storage.save_emergency(
                    conn,
                    storage.PersistedEmergency(level=0, reason=None, detail=None),
                )
                storage.append_state_transition(
                    conn,
                    entity_type="emergency",
                    entity_id="global",
                    from_state="L1",
                    to_state="L0",
                    detail="telegram_resume",
                )
            return True
        finally:
            conn.close()

    def start_worker(self) -> tuple[bool, str]:
        if self._cfg.mode == Mode.live:
            return False, "live_refused"
        if self.bot_running():
            return True, "already"
        BotController(self._data_dir).start(
            self._config_path, mode=self._cfg.mode, cwd=self._root
        )
        return BotController(self._data_dir).status().running, "started"

    def stop_worker(self) -> bool:
        BotController(self._data_dir).stop()
        return not BotController(self._data_dir).status().running

    def apply_emergency_l2(self) -> bool:
        assert self._cfg.db_path is not None
        conn = storage.connect(self._cfg.db_path)
        try:
            storage.init_schema(conn)
            engine = EmergencyEngine(conn)
            return engine.trigger(
                EmergencyLevel.level_2,
                reason="telegram_emergency",
                detail="operator",
                trigger_key="telegram:emergency",
            )
        finally:
            conn.close()

    def pause(self) -> None:
        self.pause_entries()

    def resume(self) -> bool:
        return self.resume_entries()