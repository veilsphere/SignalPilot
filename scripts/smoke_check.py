#!/usr/bin/env python3
"""Post-deploy smoke check for the SignalPilot dashboard.

Two independent checks (run either or both):

  --inproc   Build the dashboard in-process against a *copy* of the real
             database (never the live file), log in with a throwaway
             password in a temp data dir, and GET every read-only page.
             Any HTTP 5xx or exception fails the check.  This catches SQL
             that the server's SQLite version rejects (the Dec 2026
             "no such column: pos.status" outage) before users see it.
  --url URL  Hit a running dashboard: /healthz and /login must return 200.

Exit code 0 = healthy, 1 = failed.  Prints no secrets.

Examples (on the server, from the app directory):
  .venv/bin/python scripts/smoke_check.py --inproc --db data/signalpilot.db \
      --config configs/local.yaml
  .venv/bin/python scripts/smoke_check.py --url http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

# GET routes that change state or call external services; never hit them.
_SKIP_PREFIXES = (
    "/logout",
    "/lang/",
    "/theme/",
    "/view/",
    "/static",
    "/partials/tickers",
    "/partials/updates",
    "/system/updates",
)
_SKIP_PREFIXES += ("/control/", "/simple/", "/test-connection")
# Never touch anything that could act (start/stop/kill, telegram send, saves).
_SKIP_SUBSTRINGS = (
    "close", "review", "{", "start", "stop", "kill", "save", "test", "add", "remove", "emergency/",
)
_THROWAWAY_PASSWORD = "smoke-check-only-123"


def _csrf(html: str) -> str:
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    return html[start : html.index('"', start)]


def _iter_routes(routes, prefix: str = ""):  # type: ignore[no-untyped-def]
    """Flatten routes; FastAPI >=0.16x wraps include_router() in _IncludedRouter."""
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            ctx = getattr(route, "include_context", None)
            sub = str(getattr(ctx, "prefix", "") or "")
            yield from _iter_routes(inner.routes, prefix + sub)
            continue
        if getattr(route, "path", None) and getattr(route, "methods", None):
            yield _Route(prefix + route.path, set(route.methods))


class _Route:
    def __init__(self, path: str, methods: set[str]) -> None:
        self.path = path
        self.methods = methods


def _safe_get_paths(app) -> list[str]:  # type: ignore[no-untyped-def]
    paths: set[str] = set()
    for route in _iter_routes(app.routes):
        methods = getattr(route, "methods", None) or set()
        path = getattr(route, "path", "")
        if "GET" not in methods or not path:
            continue
        if path.startswith(_SKIP_PREFIXES) or any(s in path for s in _SKIP_SUBSTRINGS):
            continue
        paths.add(path)
    return sorted(paths)


def run_inproc(db: Path | None, config: Path | None) -> bool:
    print(f"sqlite library version: {sqlite3.sqlite_version}")
    ok = True
    with tempfile.TemporaryDirectory(prefix="sp-smoke-") as tmp:
        root = Path(tmp)
        (root / "data").mkdir()
        (root / "configs").mkdir()
        cfg_path = None
        if config is not None and config.is_file():
            cfg_path = root / "configs" / "local.yaml"
            shutil.copy2(config, cfg_path)
        if db is not None and db.is_file():
            # sqlite backup API gives a consistent copy even while the trader writes.
            src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            dst = sqlite3.connect(root / "data" / "signalpilot.db")
            src.backup(dst)
            src.close()
            dst.close()
        # configs/local.yaml usually has a *relative* db_path ("data/signalpilot.db").
        # Resolve it inside the temp root so the sweep only ever sees the copy,
        # never the live database of whatever directory we were started from.
        prev_cwd = os.getcwd()
        os.chdir(root)
        try:
            return _sweep(root, cfg_path, ok)
        finally:
            os.chdir(prev_cwd)


def _sweep(root: Path, cfg_path: Path | None, ok: bool) -> bool:
    from fastapi.testclient import TestClient

    from signalpilot.gui.app import create_app

    app = create_app(
        root=root,
        config_path=cfg_path,
        env_path=root / "absent.env",
        data_dir=root / "data",
    )
    client = TestClient(app, raise_server_exceptions=False)
    page = client.get("/login")
    if page.status_code != 200:
        print(f"FAIL GET /login -> {page.status_code}")
        return False
    r = client.post(
        "/login",
        data={
            "csrf_token": _csrf(page.text),
            "username": "admin",
            "new_password": _THROWAWAY_PASSWORD,
            "confirm_password": _THROWAWAY_PASSWORD,
        },
        follow_redirects=False,
    )
    if r.status_code != 303 or "error" in r.headers.get("location", ""):
        print(f"FAIL POST /login -> {r.status_code} {r.headers.get('location', '')}")
        return False
    print("ok   POST /login -> 303")
    for path in _safe_get_paths(app):
        try:
            resp = client.get(path, follow_redirects=True)
            code = resp.status_code
        except Exception as exc:  # noqa: BLE001 - report and keep going
            code = f"exception {type(exc).__name__}: {exc}"
        bad = not isinstance(code, int) or code >= 500
        ok = ok and not bad
        print(f"{'FAIL' if bad else 'ok  '} GET {path} -> {code}")
    return ok


def run_url(base: str) -> bool:
    ok = True
    for path in ("/healthz", "/login"):
        url = base.rstrip("/") + path
        try:
            import ssl

            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE  # self-signed installs are allowed here
            with urllib.request.urlopen(url, timeout=15, context=ctx) as resp:  # noqa: S310
                code = resp.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        except Exception as exc:  # noqa: BLE001
            code = f"error {exc}"
        good = code == 200
        ok = ok and good
        print(f"{'ok  ' if good else 'FAIL'} {url} -> {code}")
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inproc", action="store_true", help="in-process page sweep against a DB copy")
    ap.add_argument("--db", type=Path, help="database to copy for --inproc")
    ap.add_argument("--config", type=Path, help="config yaml to copy for --inproc")
    ap.add_argument("--url", help="base URL of a running dashboard")
    args = ap.parse_args(argv)
    if not args.inproc and not args.url:
        ap.error("pass --inproc and/or --url")
    ok = True
    if args.inproc:
        ok = run_inproc(args.db, args.config) and ok
    if args.url:
        ok = run_url(args.url) and ok
    print("SMOKE CHECK PASSED" if ok else "SMOKE CHECK FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
