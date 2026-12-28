# Security Policy — SignalPilot Atlas

1. Fail-closed trading safety: Live orders require explicit Live config, arming, healthy reconcile, and inactive Kill Switch.
2. Minimum exchange API permissions: Read + Trade only. Never enable Withdraw/Transfer.
3. Separate MyTraderBot keys: read-only signal token + dedicated 0600 write:execution-events key.
4. Hardened Web GUI: strict CSP (script-src self; object-src none), mandatory auth wall, CSRF on all POSTs, rate limiting.
5. Never commit .env, key files, or SQLite databases. See docs/SECURITY_AUDIT_REPORT.md for full audit.
