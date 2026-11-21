"""PyInstaller entry: launch the local GUI on loopback."""

from __future__ import annotations

from signalpilot.gui import run_gui


def main() -> None:
    run_gui(host="127.0.0.1", port=8765, open_browser=True)


if __name__ == "__main__":
    main()
