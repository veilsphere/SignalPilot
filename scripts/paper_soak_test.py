"""Isolated Paper-mode stability soak & TTFB benchmark for SignalPilot Atlas.

Default duration is 86400s (24 hours) for overnight soak validation; pass
--duration 300 for a 5-minute release-candidate verification run.
Strictly isolated: temp directory, Paper mode, null keyring, zero real orders.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

from signalpilot.storage import db as storage

ROUTES = [
    "/healthz",
    "/",
    "/risk",
    "/system/positions",
    "/system/orders",
    "/system/signals",
    "/system/performance",
    "/system/troubleshooting",
    "/api/risk/export",
    "/partials/operator-safety",
    "/partials/status",
]


def _read_rss_mb(pid: int) -> float | None:
    try:
        txt = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        m = re.search(r"VmRSS:\s+(\d+)\s+kB", txt)
        if m:
            return round(int(m.group(1)) / 1024.0, 2)
    except OSError:
        return None
    return None


def _read_cpu_sec(pid: int) -> float | None:
    try:
        parts = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()
        utime = int(parts[13])
        stime = int(parts[14])
        hz = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        return round((utime + stime) / float(hz), 3)
    except Exception:
        return None


def _start_server(root: Path, port: int) -> subprocess.Popen[str]:
    env = os.environ.copy()
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
    env["PYTHONPATH"] = str(Path.cwd())
    code = (
        "from pathlib import Path; import uvicorn; "
        "from signalpilot.gui.app import create_app; "
        f"r = Path({str(root)!r}); "
        "app = create_app(root=r, config_path=r/'local.yaml', "
        "env_path=r/'.env', data_dir=r/'data'); "
        f"uvicorn.run(app, host='127.0.0.1', port={port}, log_level='warning')"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )


def _wait_ready(base: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base}/healthz", timeout=2.0).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError("Isolated Paper server did not become ready in time")


def _login(client: httpx.Client, base: str) -> None:
    r = client.get(f"{base}/login")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.text)
    csrf = m.group(1) if m else ""
    pw = "AtlasSoakPass2026!"
    client.post(
        f"{base}/login",
        data={"csrf_token": csrf, "password": pw, "password_confirm": pw},
        follow_redirects=True,
    )
    client.get(f"{base}/view/pro", follow_redirects=True)


def run_soak(duration_sec: int, port: int, out_json: Path | None) -> dict:
    started_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    with tempfile.TemporaryDirectory(prefix="sp_paper_soak_") as tmp:
        root = Path(tmp)
        base = f"http://127.0.0.1:{port}"
        proc = _start_server(root, port)
        try:
            _wait_ready(base)
            rss_samples: list[float] = []
            latencies: dict[str, list[float]] = {r: [] for r in ROUTES}
            errors = 0
            sqlite_lock_errors = 0
            total_requests = 0
            cycles = 0
            db_path = root / "data" / "signalpilot.db"

            with httpx.Client(timeout=10.0, follow_redirects=True) as client:
                _login(client, base)
                rss0 = _read_rss_mb(proc.pid)
                if rss0 is not None:
                    rss_samples.append(rss0)
                db_start_kb = round(db_path.stat().st_size / 1024.0, 1) if db_path.exists() else 0.0

                t_start = time.monotonic()
                t_end = t_start + duration_sec
                restarted = False

                while time.monotonic() < t_end:
                    cycles += 1
                    try:
                        conn = storage.connect(db_path)
                        storage.init_schema(conn)
                        sid = f"soak-sig-{cycles % 10}"
                        storage.upsert_processed(
                            conn,
                            signal_id=sid,
                            status="active",
                            raw_hash=f"h-{sid}",
                            symbol="ETH/USDT",
                            side="long",
                        )
                        storage.upsert_position(
                            conn,
                            signal_id=sid,
                            symbol="ETH/USDT",
                            side="long",
                            qty=0.25,
                            entry_price=1550.0,
                            status="open",
                            has_stop=True,
                        )
                        conn.close()
                    except Exception:
                        sqlite_lock_errors += 1

                    for route in ROUTES:
                        t0 = time.perf_counter()
                        try:
                            resp = client.get(f"{base}{route}")
                            ms = (time.perf_counter() - t0) * 1000.0
                            latencies[route].append(ms)
                            total_requests += 1
                            if resp.status_code != 200:
                                errors += 1
                        except Exception:
                            errors += 1

                    rss = _read_rss_mb(proc.pid)
                    if rss is not None:
                        rss_samples.append(rss)

                    if not restarted and (time.monotonic() - t_start) >= duration_sec * 0.5:
                        restarted = True
                        proc.terminate()
                        proc.wait(timeout=10)
                        proc = _start_server(root, port)
                        _wait_ready(base)
                        _login(client, base)

                    rem = t_end - time.monotonic()
                    if rem > 0:
                        time.sleep(min(1.5, rem))

                actual_sec = round(time.monotonic() - t_start, 2)
                cpu_sec = _read_cpu_sec(proc.pid)
                db_end_kb = round(db_path.stat().st_size / 1024.0, 1) if db_path.exists() else 0.0
                conn = storage.connect(db_path)
                open_pos_count = len(storage.list_open_positions(conn))
                proc_sig_count = storage.count_processed_signals(conn)
                conn.close()
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()

    route_stats = {}
    for r, vals in latencies.items():
        if vals:
            sv = sorted(vals)
            p95 = sv[min(len(sv) - 1, int(len(sv) * 0.95))]
            route_stats[r] = {
                "count": len(vals),
                "min_ms": round(min(vals), 2),
                "median_ms": round(statistics.median(vals), 2),
                "p95_ms": round(p95, 2),
                "max_ms": round(max(vals), 2),
            }

    static_dir = Path("signalpilot/gui/static")
    asset_sizes = {}
    for name in [
        "app.js",
        "style.css",
        "ui.css",
        "console.css",
        "vendor/htmx.min.js",
        "vendor/chart.umd.min.js",
    ]:
        p = static_dir / name
        if p.exists():
            asset_sizes[name] = p.stat().st_size

    report = {
        "started_at": started_at,
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "target_duration_sec": duration_sec,
        "actual_duration_sec": actual_sec,
        "cycles": cycles,
        "total_requests": total_requests,
        "http_errors": errors,
        "sqlite_lock_errors": sqlite_lock_errors,
        "mid_soak_restart_verified": restarted,
        "duplicate_positions_detected": max(0, open_pos_count - min(cycles, 10)),
        "open_positions_after_soak": open_pos_count,
        "processed_signals_after_soak": proc_sig_count,
        "rss_mb": {
            "start": rss_samples[0] if rss_samples else None,
            "peak": max(rss_samples) if rss_samples else None,
            "end": rss_samples[-1] if rss_samples else None,
        },
        "server_cpu_sec_post_restart": cpu_sec,
        "db_size_kb": {"start": db_start_kb, "end": db_end_kb},
        "route_ttfb_ms": route_stats,
        "asset_sizes_bytes": asset_sizes,
    }
    if out_json:
        out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="SignalPilot Atlas Paper Stability Soak Test")
    ap.add_argument(
        "--duration", type=int, default=86400, help="Soak duration in seconds (default 86400 = 24h)"
    )
    ap.add_argument("--port", type=int, default=18766, help="Localhost port")
    ap.add_argument("--out", type=Path, default=None, help="Optional JSON output path")
    args = ap.parse_args()
    rep = run_soak(args.duration, args.port, args.out)
    keys = [
        "actual_duration_sec",
        "cycles",
        "total_requests",
        "http_errors",
        "sqlite_lock_errors",
        "mid_soak_restart_verified",
        "duplicate_positions_detected",
        "rss_mb",
        "db_size_kb",
    ]
    print(json.dumps({k: rep[k] for k in keys}, indent=2))


if __name__ == "__main__":
    main()
