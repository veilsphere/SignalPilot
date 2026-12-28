# SignalPilot Atlas — Web & JSON API Reference

- GET /healthz — Public liveness probe (200 OK).
- GET /api/troubleshooting — Authenticated, read-only, rate-limited (30 req/min, 429 + Retry-After, Cache-Control: no-store) JSON diagnostic report (15 conditions).
- GET /api/risk/export & GET /api/risk/breakdown — Authenticated scoped risk snapshots.
- GET /api/signals/timeline — Authenticated signal decision timeline.
- GET /partials/operator-safety — Authenticated read-only HTMX safety strip partial.
- Outbound MyTraderBot Lifecycle Contract: POST https://mytraderbot.online/api/v1/ext/execution-events (Bearer write:execution-events; live-only ORDER_FILLED & ENTRY_EXPIRED).
