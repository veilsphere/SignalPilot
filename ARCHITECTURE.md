# SignalPilot Atlas — Architecture Overview

- Signal Ingestion (signalpilot/signals/): Polls MyTraderBot, validates entry_expires_at/expires_at deadlines, enforces idempotency.
- Risk & Guardian (signalpilot/risk/, guardian.py, emergency/): Portfolio caps, sizing, L1/L2/L3 controls, fail-closed Live arming.
- Execution Engine (signalpilot/execution/): Entry orders, protective SL/TP, partial fills, TTL cancellation, exchange reconciliation.
- Lifecycle Feedback (signalpilot/feedback/mtb.py): Outbox delivery of live ORDER_FILLED and ENTRY_EXPIRED events to MyTraderBot.
- Storage (signalpilot/storage/db.py): SQLite WAL database with migrations, audit trails, and outbox queue.
- Atlas Web GUI (signalpilot/gui/): FastAPI + Jinja2 + HTMX + Chart.js + CSP-clean app.js, 12 locales, Troubleshooting Center.
