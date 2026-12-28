# SignalPilot Atlas RC1 — Release Notes (rc/atlas-v1)

## Highlights
- **Unified Execution & Lifecycle Delivery**: Cleanly integrates SignalPilot Atlas UI & A01–A14 audit remediations with MyTraderBot live execution-event delivery (ORDER_FILLED & ENTRY_EXPIRED, merge commit 906209e8, zero conflicts).
- **Evidence-Based Troubleshooting Center**: New /system/troubleshooting page and authenticated rate-limited GET /api/troubleshooting endpoint covering all 15 operational diagnostic conditions with automatic secret redaction.
- **100% 12-Locale Localization**: All 1,280 keys completed across en, fa, ar, de, fr, es, tr, ru, zh, ja, ko, pt (0 missing/extra/placeholder/untranslated errors; 408 priority safety/risk keys audited).
- **Security & Dependency Hardening**: Strict CSP (script-src self; object-src none), zero inline JS, CSRF & auth walls, filelock upgraded to 4.7.0 (resolving 30 CVEs), zero secrets in tracked files/git history/ZIP.
- **Performance & Polling**: Visibility-aware polling pauses completely on hidden tabs (visibilitychange) with honest disconnect tracking; median TTFB < 20ms across all main routes.
- **Quality & Testing**: 1,268/1,268 pytest tests passing, 0 Ruff lint/format errors, 88/88 Chromium + Firefox Playwright QA visits passing with 0 errors, 42 desktop+mobile+locale screenshots, and 24-hour Paper soak test running.

## Known Limitations
- WebKit Playwright suite could not launch on Arch Linux due to missing Ubuntu-ABI shared libraries (libicu74, libxml2).
- Core constraints.txt and clean venv have **0 known CVEs** (filelock upgraded to 4.7.0; orjson removed from constraints.txt). Only the optional .[exchange] (ccxt) extra pulls orjson upstream.
- Independent human native-speaker review has not been performed for the 10 non-EN/FA languages.
- 24-hour Paper soak test is currently in progress (launched in isolated Paper mode; final 24h report pending completion).
