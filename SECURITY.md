# Security Posture

**Phase 0 assessment.** No penetration test; code and test review only.

## Threat model (summary)

- Attacker with dashboard access could change config, pause/kill, or enable live if they bypass GUI auth.
- Attacker with webhook signing secret could forge signals → financial loss if process is **running** in live mode.
- Attacker with exchange API keys (from host) could trade outside SignalPilot — keys are user-managed.
- Supply chain: PyPI deps (ccxt, fastapi, etc.) — no automated audit in CI documented here.

## Controls in place

| Control | Implementation |
|---------|----------------|
| No secrets in YAML commits | `config.py` secret field hints |
| Env-based secrets | `secrets.py`, `.env.example` |
| Live CLI gate | `cli._refuse_live_without_flag` |
| Webhook HMAC | `verify_mtb_signature`, constant-time compare |
| Timestamp replay window | ±300s webhook |
| Log redaction helpers | CLI + `tests/test_redaction.py` |
| Withdrawal acknowledgement | CCXT adapter config flag |
| Single instance | `InstanceLock` + stale PID break reduces DB corruption |
| Optional `.env` encryption | Fernet when `SIGNALPILOT_SECRETS_KEY` set (`security/at_rest.py`) |
| Default paper | `Mode.paper` in config defaults |

## Gaps vs master prompt

- API keys **not** in SQLite; `.env` values may be Fernet-encrypted locally when `SIGNALPILOT_SECRETS_KEY` is set (not KMS).
- No RBAC roles (admin/operator/viewer).
- No webhook rate limiting / IP allowlist in core (may exist at reverse proxy).
- No credential rotation workflow.
- No TLS termination docs for production (use reverse proxy — see RUNBOOK).
- Telegram sensitive commands: partial implementation.
- No dependency vulnerability gate in documented CI step (verify `.github/workflows` separately).

## Developer rules

- Never commit `.env`, real keys, or MTB signing secrets.
- Never print secrets in TEST_REPORT, logs, or AI output.
- Tests use fixtures/respx only — no network trading.
- Do not enable `Mode.live` during development.

## KuCoin / exchange keys

- Trade-only, withdrawal disabled, IP whitelist recommended (operator responsibility).
- Passphrase stored via `SIGNALPILOT_EXCHANGE_PASSPHRASE`.

## Incident response (minimal)

1. Set process to **stopped** / kill switch.  
2. Revoke API keys at exchange.  
3. Rotate MTB key and webhook signing secret.  
4. Restore DB from backup if integrity doubted.  

Details: `RUNBOOK.md`.