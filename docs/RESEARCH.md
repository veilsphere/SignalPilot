# MyTraderBot public API research

Verified **2026-11-09** without login (see also public docs).

## Sources

- Docs: https://mytraderbot.online/en/docs/api
- Base URL: `https://mytraderbot.online/api/v1`

## Auth

- Header: `X-API-Key: mtb_live_…`
- Keys created in the user panel → API; shown once; max 3
- Default scope: `read:signals`
- Unauthenticated `GET /api/v1/ext/signals` → HTTP 401 `{"detail":"api_key_required"}`

## Documented subscriber routes

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/ext/me` | Account / plan summary |
| GET | `/ext/signals` | Query: `only_open`, `symbol`, `limit` |
| GET | `/ext/signals/{id}` | Single signal |
| GET | `/ext/journal` | Optional helper |
| GET | `/ext/journal/stats` | Optional helper |
| GET | `/ext/performance` | Optional helper (site-reported stats) |

Do **not** call `/lab/*` with subscriber keys.

## Limits / behavior

- ~60 requests/minute (SignalPilot client defaults to ≤ 50/min)
- Plan gates and signal delay match the web app
- The API **does not place orders**
- No public OpenAPI file
- No documented webhook / WebSocket / HMAC (Phase S on the site repo)
- Signal JSON field list is **not** published on the docs page → client uses a tolerant normalizer with aliases

## Implications for SignalPilot

- Poll `GET /ext/signals?only_open=true` as the MVP path
- Infer closes when a previously open id disappears from the open list (config `signals.infer_close_when_missing`, default true) until the site adds explicit close events
- Optional local webhook receiver is ready for a future site push contract; unused until then
