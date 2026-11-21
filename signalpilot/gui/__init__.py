"""Local web dashboard (FastAPI + server-rendered HTML). Bind 127.0.0.1 by default."""

from __future__ import annotations

from signalpilot.gui.app import create_app, run_gui

__all__ = ["create_app", "run_gui"]
