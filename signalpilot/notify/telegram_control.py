"""Optional execution control surface for Telegram (no network)."""

from __future__ import annotations

from typing import Any, Protocol

from signalpilot.emergency.engine import EmergencyLevel


class ExecutionControl(Protocol):
    def pause(self) -> None: ...

    def resume(self) -> None: ...

    @property
    def emergency(self) -> Any: ...

    @property
    def config(self) -> Any: ...

    @property
    def adapter(self) -> Any: ...


class ManagerExecutionControl:
    def __init__(self, manager: ExecutionControl) -> None:
        self._manager = manager

    def pause(self) -> None:
        self._manager.pause()

    def resume(self) -> bool:
        from signalpilot.storage import db as storage

        emerg = storage.load_emergency(self._manager.conn)
        if int(emerg.level) >= int(EmergencyLevel.level_2):
            return False
        if self._manager.risk_guard.state.killed:
            return False
        try:
            self._manager.start()
        except RuntimeError:
            return False
        return True

    def apply_emergency_l2(self) -> bool:
        fired = self._manager.emergency.trigger(
            EmergencyLevel.level_2,
            reason="telegram_emergency",
            detail="operator",
            trigger_key="telegram:emergency",
        )
        if fired:
            self._manager.emergency.apply_actions(
                self._manager.adapter,
                l3_reduce_pct=self._manager.config.emergency.l3_reduce_pct,
                market_type=self._manager.config.exchange.market_type,
                auto_apply_l3=False,
            )
        return fired

    def close_signal(self, signal_id: str, *, actor: str, source: str) -> dict[str, object]:
        from signalpilot.execution.operator_close import close_open_signal

        return close_open_signal(
            cfg=self._manager.config,
            conn=self._manager.conn,
            signal_id=signal_id,
            actor=actor,
            source=source,
            manager=self._manager,
        )

