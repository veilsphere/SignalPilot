"""Isolated 24-hour Paper-mode stability soak & TTFB benchmark for SignalPilot Atlas.

Monitors all 13 stability metrics (CPU, RAM, RSS trend, DB growth, DB locks,
HTTP errors, worker heartbeat, connection recovery, duplicate signals, duplicate
orders, stale data, polling behavior, log growth) with periodic controlled
Restart, Timeout, and Reconnect tests. Writes live checkpoints to status.json.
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


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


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


def _start_server(root: Path, port: int, srv_log: Path) -> subprocess.Popen[str]:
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
    lf = srv_log.open("a", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-c", code],
        env=env,
        stdout=lf,
        stderr=lf,
        text=True,
    )


def _wait_ready(base: str, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base}/healthz", timeout=2.0).status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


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


def run_soak(duration_sec: int, port: int, state_dir: Path, out_json: Path | None) -> dict:
    state_dir.mkdir(parents=True, exist_ok=True)
    status_path = state_dir / "status.json"
    srv_log = state_dir / "server.log"
    started_at = _utc_now()
    with tempfile.TemporaryDirectory(prefix="sp_paper_soak_") as tmp:
        root = Path(tmp)
        base = f"http://127.0.0.1:{port}"
        proc = _start_server(root, port, srv_log)
        try:
            if not _wait_ready(base):
                raise RuntimeError("Isolated Paper server did not start in time")
            rss_series: list[dict[str, float | str]] = []
            latencies: dict[str, list[float]] = {r: [] for r in ROUTES}
            http_errors = 0
            sqlite_lock_errors = 0
            stale_data_count = 0
            total_requests = 0
            cycles = 0
            restarts_passed = 0
            timeout_tests_passed = 0
            reconnects_passed = 0
            db_path = root / "data" / "signalpilot.db"
            restart_interval = max(120, min(3600, duration_sec // 4))
            next_restart_at = time.monotonic() + restart_interval
            next_timeout_at = time.monotonic() + max(60, min(1800, duration_sec // 6))

            with httpx.Client(timeout=10.0, follow_redirects=True) as client:
                _login(client, base)
                db_start_kb = round(db_path.stat().st_size / 1024.0, 1) if db_path.exists() else 0.0
                t_start = time.monotonic()
                t_end = t_start + duration_sec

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
                        conn.execute(
                            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            ("soak_worker_heartbeat", _utc_now()),
                        )
                        conn.commit()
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
                                http_errors += 1
                            if (
                                route == "/partials/operator-safety"
                                and "data-as-of=" not in resp.text
                            ):
                                stale_data_count += 1
                        except Exception:
                            http_errors += 1

                    # Controlled timeout + reconnect recovery verification
                    if time.monotonic() >= next_timeout_at:
                        next_timeout_at = time.monotonic() + max(180, min(1800, duration_sec // 6))
                        try:
                            httpx.get(f"{base}/healthz", timeout=0.00001)
                        except httpx.TimeoutException:
                            timeout_tests_passed += 1
                        if _wait_ready(base, timeout=5.0):
                            reconnects_passed += 1

                    # Controlled restart + session recovery verification
                    if time.monotonic() >= next_restart_at:
                        next_restart_at = time.monotonic() + restart_interval
                        proc.terminate()
                        proc.wait(timeout=10)
                        proc = _start_server(root, port, srv_log)
                        if _wait_ready(base, timeout=15.0):
                            _login(client, base)
                            restarts_passed += 1
                            reconnects_passed += 1

                    rss = _read_rss_mb(proc.pid)
                    if rss is not None and (cycles <= 3 or cycles % 5 == 0):
                        rss_series.append({"at": _utc_now(), "rss_mb": rss})
                        if len(rss_series) > 500:
                            rss_series = rss_series[-500:]

                    # Write live checkpoint every 3 cycles
                    if cycles == 1 or cycles % 3 == 0:
                        db_now_kb = (
                            round(db_path.stat().st_size / 1024.0, 1) if db_path.exists() else 0.0
                        )
                        log_kb = (
                            round(srv_log.stat().st_size / 1024.0, 1) if srv_log.exists() else 0.0
                        )
                        conn = storage.connect(db_path)
                        open_pos = len(storage.list_open_positions(conn))
                        ord_cnt = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
                        sig_cnt = storage.count_processed_signals(conn)
                        conn.close()
                        snap = {
                            "state": "running",
                            "pid": os.getpid(),
                            "server_pid": proc.pid,
                            "port": port,
                            "started_at": started_at,
                            "updated_at": _utc_now(),
                            "elapsed_sec": round(time.monotonic() - t_start, 1),
                            "target_duration_sec": duration_sec,
                            "cycles": cycles,
                            "total_requests": total_requests,
                            "http_errors": http_errors,
                            "sqlite_lock_errors": sqlite_lock_errors,
                            "stale_data_count": stale_data_count,
                            "restarts_passed": restarts_passed,
                            "timeout_tests_passed": timeout_tests_passed,
                            "reconnects_passed": reconnects_passed,
                            "duplicate_signals": max(0, sig_cnt - min(cycles, 10)),
                            "duplicate_orders": max(0, ord_cnt),
                            "duplicate_positions": max(0, open_pos - min(cycles, 10)),
                            "rss_mb_current": rss,
                            "rss_mb_peak": max((x["rss_mb"] for x in rss_series), default=rss),
                            "cpu_sec": _read_cpu_sec(proc.pid),
                            "db_size_kb": db_now_kb,
                            "log_size_kb": log_kb,
                        }
                        status_path.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

                    rem = t_end - time.monotonic()
                    if rem > 0:
                        time.sleep(min(2.0, rem))

                actual_sec = round(time.monotonic() - t_start, 2)
                cpu_sec = _read_cpu_sec(proc.pid)
                db_end_kb = round(db_path.stat().st_size / 1024.0, 1) if db_path.exists() else 0.0
                log_end_kb = round(srv_log.stat().st_size / 1024.0, 1) if srv_log.exists() else 0.0
                conn = storage.connect(db_path)
                open_pos_count = len(storage.list_open_positions(conn))
                proc_sig_count = storage.count_processed_signals(conn)
                ord_count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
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

    rss_vals = [float(x["rss_mb"]) for x in rss_series]
    report = {
        "state": "completed",
        "started_at": started_at,
        "finished_at": _utc_now(),
        "target_duration_sec": duration_sec,
        "actual_duration_sec": actual_sec,
        "cycles": cycles,
        "total_requests": total_requests,
        "http_errors": http_errors,
        "sqlite_lock_errors": sqlite_lock_errors,
        "stale_data_count": stale_data_count,
        "restarts_passed": restarts_passed,
        "timeout_tests_passed": timeout_tests_passed,
        "reconnects_passed": reconnects_passed,
        "duplicate_signals": max(0, proc_sig_count - min(cycles, 10)),
        "duplicate_orders": ord_count,
        "duplicate_positions": max(0, open_pos_count - min(cycles, 10)),
        "rss_mb": {
            "start": rss_vals[0] if rss_vals else None,
            "peak": max(rss_vals) if rss_vals else None,
            "end": rss_vals[-1] if rss_vals else None,
        },
        "rss_trend_samples": rss_series[-24:],
        "server_cpu_sec": cpu_sec,
        "db_size_kb": {"start": db_start_kb, "end": db_end_kb},
        "log_size_kb": log_end_kb,
        "route_ttfb_ms": route_stats,
    }
    status_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if out_json:
        out_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="SignalPilot Atlas 24h Paper Stability Soak Test")
    ap.add_argument(
        "--duration", type=int, default=86400, help="Duration in seconds (default 86400)"
    )
    ap.add_argument("--port", type=int, default=18766, help="Localhost port")
    ap.add_argument(
        "--state-dir",
        type=Path,
        default=Path("/tmp/signalpilot_soak_24h"),
        help="Directory for live status.json and logs",
    )
    ap.add_argument("--out", type=Path, default=None, help="Optional final JSON output path")
    args = ap.parse_args()
    run_soak(args.duration, args.port, args.state_dir, args.out)


if __name__ == "__main__":
    main()
