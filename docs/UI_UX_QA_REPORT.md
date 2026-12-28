# SignalPilot Atlas — Multi-Browser UI/UX QA Report

## Browser Matrix
- **Chromium (156.0.8078.73)**: TESTED — 44 visits (15 pages desktop+mobile, 12 locales, Light/Dark, RTL/LTR, Simple/Pro, 360/390/768/1440px).
- **Firefox (159.0)**: TESTED — 44 visits (identical 44-visit matrix).
- **WebKit (27.2 (downloaded))**: NOT TESTED — Launch blocked on Arch Linux due to missing Ubuntu-ABI shared libraries (libicu74, libxml2) required by Playwright WebKit build.

## Matrix Completion Counts
- **Completed Browser Suites**: 2 / 3 (Chromium + Firefox)
- **Completed Page/Locale/Viewport Visits**: 88 (44 Chromium + 44 Firefox)
- **Uncompleted Visits**: 44 (WebKit blocked by missing Ubuntu-ABI libs libicu74/libxml2 on Arch Linux)

## Zero-Error Acceptance Metrics (Across All 88 Completed Visits)
- Non-200: 0 | JS Errors: 0 | CSP Errors: 0 | Broken Images: 0 | Duplicate IDs: 0 | Horizontal Overflow Pages: 0 | RTL Mismatches: 0

## Real Screenshots Inventory (42 PNGs in docs/qa-screenshots/)
- 15 Desktop (1440x900) + 15 Mobile (390x844) covering: Login, Dashboard (Pro), Simple Dashboard, Signals, Positions, Orders, Performance, Risk Management, Guardian, Troubleshooting Center, Exchange Setup, Telegram, System Health, Emergency Controls, Settings.
- 12 Language Dashboards (1440x900): en, fa, ar, de, fr, es, tr, ru, zh, ja, ko, pt.

## WebKit Blocker Evidence
- Checked Arch host (admin): neither docker nor podman is installed, and Playwright WebKit 27.2 requires Ubuntu-ABI libicu74/libxml2.
- Checked sandboxed Debian 13 box: Playwright WebKit requires system libraries (libevent-2.1.so.7, libgstgl-1.0.so.0, libgstcodecparsers-1.0.so.0, libavif.so.16, libmanette-0.2.so.0, libenchant-2.so.2) without root/Docker.
- Resolution: Run the 44 WebKit combinations in CI using mcr.microsoft.com/playwright container without altering host OS libraries.
