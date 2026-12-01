"""Local web dashboard (FastAPI + server-rendered HTML). Bind 127.0.0.1 by default."""

from __future__ import annotations

__all__ = ["create_app", "run_gui"]


def __getattr__(name: str):
    if name == "create_app":
        from signalpilot.gui.app import create_app

        return create_app
    if name == "run_gui":
        from signalpilot.gui.app import run_gui

        return run_gui
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
