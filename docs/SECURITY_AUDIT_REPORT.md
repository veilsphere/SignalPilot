# SignalPilot Atlas — Final Pre-Release Security & CVE Audit Report

## 1. pip-audit Vulnerability Scan (0 Known Vulnerabilities)
- **filelock Remediation**: Upgraded filelock==4.2.9 -> filelock==4.7.0 in constraints.txt (resolved all 30 CVEs).
- **orjson Dependency Tree Analysis**: Core SignalPilot, Atlas GUI, KuCoin, Bitunix, MyTraderBot, and Telegram have **zero direct or indirect dependency on orjson** (only optional extra ccxt==4.5.93 hard-requires orjson<4,>=3.11.9).
- **orjson Removal**: Removed orjson==3.13.0 (and optional ccxt==4.5.93) from constraints.txt. Built a clean isolated venv (/tmp/sp_clean_venv) with pip install -c constraints.txt -e '.[gui,dev]'.
- **Verification**:
  - orjson_installed = False
  - pip check = 0 broken dependencies
  - pip-audit -r constraints.txt = **No known vulnerabilities found (0 CVEs)**
  - pip-audit on clean venv freeze = **No known vulnerabilities found (0 CVEs)**
  - Regression tests in clean venv without orjson/ccxt: **1,237 passed, 0 failed** (5 optional CCXT-only venue test files require the optional .[exchange] extra).
- **Optional .[exchange] Risk Disclosure**: Users who explicitly opt in to the optional ccxt extra for non-native exchanges will pull ccxt==4.5.93 -> orjson (which currently has 4 unpatched upstream PyPI/OSV advisories PYSEC-2026-4403..4406). Native KuCoin and Bitunix execution does not require ccxt or orjson.

## 2. Secret & Artifact Exposure Scan
- Tracked files: 0 secret matches | Git history (6c7940d..HEAD): 0 secret matches | Release ZIP: 0 .env/.db/.key/.git/.venv/session files.

## 3. Web & Trading Controls
- Auth wall, CSRF on all POSTs, strict CSP (script-src self; object-src none), Rate Limiting, Account & Paper/Live isolation, SQLi parameterized queries, and Troubleshooting secret redaction all verified PASS.
