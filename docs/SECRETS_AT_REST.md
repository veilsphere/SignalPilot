# Secrets at rest (2026-12-01)

## Current behavior

- Exchange and MTB credentials load from `SIGNALPILOT_*` environment variables or optional OS **keyring** (`signalpilot.secrets`).
- GUI / CLI writes `.env` with restrictive file permissions (`envfile.py`); values are **not** stored in SQLite.
- YAML config rejects inline secret-shaped keys (`config.refuse_inline_secrets`).
- Logs and reports use redaction helpers; analytics/feedback outbox strips secret-shaped keys.

## Optional local Fernet encryption (`.env` on disk)

When the operator sets **`SIGNALPILOT_SECRETS_KEY`** to a valid Fernet key (e.g. `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`), SignalPilot encrypts a fixed set of secret env keys on **write** and decrypts on **read**:

- `SIGNALPILOT_MTB_API_KEY`, `SIGNALPILOT_EXCHANGE_API_KEY`, `SIGNALPILOT_EXCHANGE_API_SECRET`, `SIGNALPILOT_EXCHANGE_PASSPHRASE`, `SIGNALPILOT_EXCHANGE_UID`, `SIGNALPILOT_SIGNING_SECRET`, `SIGNALPILOT_TELEGRAM_BOT_TOKEN`

Ciphertext is prefixed with `enc:v1:` so plaintext and encrypted values can coexist during migration.

Implementation: `signalpilot.security.at_rest` (dependency: `cryptography`). This is **local key encryption**, not cloud KMS or HSM.

If the key is missing or wrong, encrypted values decrypt to empty and a warning is logged (never the ciphertext in logs).

## Gap vs master prompt

- SQLite does **not** encrypt API keys (none are persisted in DB by design).
- No KMS/HSM integration — **intentionally not invented** in this repo.
- Multi-host secret sync is an operator concern (secure backup of Fernet key + `.env`).

## Operator requirements for production

1. Set `SIGNALPILOT_SECRETS_KEY` on the host that writes `.env`, and restrict who can read it (same sensitivity as the secrets themselves).
2. Filesystem encryption at rest (full-disk or home directory).
3. `chmod 600 .env`; restrict backup archives to encrypted storage.
4. Trade-only, withdrawal-disabled exchange keys; rotate on compromise.
5. SSH tunnel or TLS reverse proxy for dashboard; never expose GUI on `0.0.0.0` without password.

## Future (optional)

- Field-level encryption for any future credential table would use a dedicated DB key — **not implemented** until a stored-secret schema is required.