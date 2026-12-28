# SignalPilot Atlas — Pre-Release Security & CVE Audit Report

## 1. pip-audit Vulnerability Scan (Isolated Venv)
- **Tool**: pip-audit executed in isolated /tmp/sp_audit_venv against both constraints.txt and read-only snapshot of SignalPilot .venv.
- **Initial Findings**: 38 entries across 2 packages: filelock==4.2.9 (30 CVEs, fixed in >=4.3.0) and orjson==3.13.0 (4 unique advisories PYSEC-2026-4403..4406, listed twice across PyPI/OSV, no upstream fix version available yet).
- **Remediation Applied**: Upgraded filelock==4.2.9 -> filelock==4.7.0 in constraints.txt. Re-running pip-audit confirmed **0 remaining filelock CVEs**.
- **Remaining Upstream Advisory (Honest Disclosure)**: orjson==3.13.0 is currently the latest release on PyPI with no upstream patch yet; SignalPilot has **zero direct imports of orjson** (transitive dependency only). Monitor PyPI for patched orjson release.

## 2. Secret & Artifact Exposure Scan
- **Tracked Working Tree**: 0 secret pattern matches (TRACKED_SECRETS=0).
- **Publishable Git History (6c7940d..HEAD)**: 0 secret pattern matches (HISTORY_SECRETS=0).
- **Release ZIP Contents**: 0 .env, .db, .sqlite, .key, .pem, .git/, .venv/, or session files (only .env.example template included).

## 3. Web & Trading Security Controls Re-Verified
- Auth wall (LoginGuardMiddleware), CSRF on all POST routes, strict CSP (script-src self; object-src none; 0 CSP violations across 88 Chromium+Firefox visits), Rate Limiting (login brute-force guard + /api/troubleshooting 30 req/min 429+Retry-After), Account & Paper/Live isolation, SQLi parameterized queries, and Troubleshooting secret redaction ([REDACTED]) all verified PASS.
