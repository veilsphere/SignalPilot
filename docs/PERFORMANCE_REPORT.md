# SignalPilot Atlas — Performance & Polling Optimization Report

## Polling & Network Efficiency (Section 12)
- **Zero nested/overlapping polling**: Single visibility-aware scheduler (`initVisibleRefresh()` in `signalpilot/gui/static/app.js`) with `inFlight` guard and `clearTimeout`.
- **Hidden-tab pause (`visibilitychange`)**: Timers pause completely when `document.hidden` is true and resume immediately when visible.
- **Honest disconnect tracking**: Tracks `data-poll-state` (`connected`/`disconnected`) and preserves `data-last-ok-at` (UTC ISO-8601) with exponential backoff up to 60s.

## Measured Route TTFB (Isolated Paper Server, 300.0s, 1958 Requests)

| Route | Samples | Min | Median | P95 | Max |
|---|---:|---:|---:|---:|---:|
| `/healthz` | 178 | 2.51 ms | 5.06 ms | 6.19 ms | 9.72 ms |
| `/` | 178 | 9.09 ms | 19.74 ms | 23.71 ms | 26.37 ms |
| `/risk` | 178 | 7.72 ms | 19.72 ms | 23.25 ms | 27.57 ms |
| `/system/positions` | 178 | 7.71 ms | 19.37 ms | 22.62 ms | 25.81 ms |
| `/system/orders` | 178 | 8.65 ms | 19.60 ms | 23.74 ms | 27.93 ms |
| `/system/signals` | 178 | 7.81 ms | 19.53 ms | 23.30 ms | 30.84 ms |
| `/system/performance` | 178 | 7.44 ms | 19.46 ms | 22.53 ms | 29.00 ms |
| `/system/troubleshooting` | 178 | 7.39 ms | 19.24 ms | 22.39 ms | 27.13 ms |
| `/api/risk/export` | 178 | 6.56 ms | 18.62 ms | 23.27 ms | 27.14 ms |
| `/partials/operator-safety` | 178 | 6.75 ms | 17.68 ms | 22.23 ms | 28.27 ms |
| `/partials/status` | 178 | 6.65 ms | 17.07 ms | 22.79 ms | 28.21 ms |

## Static Asset Footprint (Uncompressed)

| Asset | Size |
|---|---:|
| `signalpilot/gui/static/app.js` | 33,394 B (32.6 KB) |
| `signalpilot/gui/static/style.css` | 74,113 B (72.4 KB) |
| `signalpilot/gui/static/ui.css` | 19,670 B (19.2 KB) |
| `signalpilot/gui/static/console.css` | 35,443 B (34.6 KB) |
| `signalpilot/gui/static/vendor/htmx.min.js` | 48,101 B (47.0 KB) |
| `signalpilot/gui/static/vendor/chart.umd.min.js` | 205,399 B (200.6 KB) |
| **Total core JS + CSS (including HTMX & Chart.js)** | **416,120 B (406.4 KB)** |

## Server Resource Profile
- **RSS Memory**: Start 83.2 MB, Peak 83.2 MB, End 81.19 MB
- **CPU Time (post-restart half)**: 14.63 s
- **SQLite Lock / Busy Errors**: 0
