"""Telegram execution control when the GUI owns the worker (no in-process manager)."""

from __future__ import annotations

from pathlib import Path

from signalpilot.config import AppConfig, Mode
from signalpilot.emergency.engine import EmergencyEngine, EmergencyLevel
from signalpilot.gui.botctl import BotController
from signalpilot.gui.live_arm import is_live_armed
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
            return engine.clear_level_1(actor="admin", source="telegram")
        finally:
            conn.close()

    def live_start_blocked(self) -> bool:
        """Refuse only first-time LIVE arming; an existing arm file may start the unit."""
        return self._cfg.mode == Mode.live and not is_live_armed(self._data_dir)

    def start_worker(self) -> tuple[bool, str]:
        if self.live_start_blocked():
            return False, "live_refused"
        if self.bot_running():
            return True, "already"
        status = BotController(self._data_dir).start(
            self._config_path, mode=self._cfg.mode, cwd=self._root
        )
        if status.running:
            return True, "started"
        return False, "start_failed"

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

    def stop_all(self, *, actor: str, source: str) -> dict[str, object]:
        from signalpilot.envfile import load_env_file
        from signalpilot.execution.operator_close import stop_all_open_trades
        from signalpilot.gui.configio import load_app_config

        cfg = load_app_config(self._config_path if self._config_path.is_file() else None)
        load_env_file(self._root / ".env")
        assert cfg.db_path is not None
        conn = storage.connect(cfg.db_path)
        try:
            storage.init_schema(conn)
            return stop_all_open_trades(
                cfg=cfg, conn=conn, actor=actor, source=source
            )
        finally:
            conn.close()

    def close_signal(self, signal_id: str, *, actor: str, source: str) -> dict[str, object]:

        from signalpilot.envfile import load_env_file
        from signalpilot.execution.operator_close import close_open_signal
        from signalpilot.gui.configio import load_app_config

        cfg = load_app_config(self._config_path if self._config_path.is_file() else None)
        load_env_file(self._root / ".env")
        assert cfg.db_path is not None
        conn = storage.connect(cfg.db_path)
        try:
            storage.init_schema(conn)
            return close_open_signal(
                cfg=cfg,
                conn=conn,
                signal_id=signal_id,
                actor=actor,
                source=source,
            )
        finally:
            conn.close()

