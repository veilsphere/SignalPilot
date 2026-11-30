# Secrets at rest (2026-11-30)

## Current behavior

- Exchange and MTB credentials load from `SIGNALPILOT_*` environment variables or optional OS **keyring** (`signalpilot.secrets`).
- GUI writes `.env` with restrictive file permissions (`envfile.py`); values are **not** stored in SQLite.
- YAML config rejects inline secret-shaped keys (`config.refuse_inline_secrets`).
- Logs and reports use redaction helpers; analytics/feedback outbox strips secret-shaped keys.

## Gap vs master prompt

- SQLite does **not** encrypt API keys (none are persisted in DB by design).
- No KMS/HSM integration — **intentionally not invented** in this repo.

## Operator requirements for production

1. Filesystem encryption at rest (full-disk or home directory).
2. `chmod 600 .env`; restrict backup archives to encrypted storage.
3. Trade-only, withdrawal-disabled exchange keys; rotate on compromise.
4. SSH tunnel or TLS reverse proxy for dashboard; never expose GUI on `0.0.0.0` without password.

## Future (optional)

- Field-level encryption for any future credential table would use a single `SIGNALPILOT_DB_ENCRYPTION_KEY` (32-byte base64) and AES-GCM — **not implemented** until a stored-secret schema is required.

## Safe local improvement (implemented)

- Credentials are not written to SQLite; only env/keyring paths. Feedback outbox strips secret-shaped keys before enqueue (`feedback/mtb.py`). No KMS added.