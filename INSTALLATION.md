# SignalPilot Atlas — Installation & Beginner Connection Guide

## 1. Prerequisites
- Linux (Ubuntu 22.04+/24.04+, Debian 12+, or Arch Linux), Python 3.11+.

## 2. Local Paper Installation
```bash
git clone https://github.com/veilsphere/SignalPilot.git && cd SignalPilot
python3 -m venv .venv && source .venv/bin/activate
pip install -c constraints.txt -e ".[gui,exchange]"
PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring .venv/bin/python -m signalpilot.gui.app
```
Open http://127.0.0.1:8000, set your first-run password on /login, and verify Paper mode.

## 3. Connecting KuCoin Safely
1. In KuCoin API Management, create an API-Based Trading key with General + Trade permissions ONLY.
2. NEVER enable Withdraw or Transfer permissions. Whitelist your server IP.
3. Enter API Key, Secret, and Passphrase in /setup and run Test Connection in Paper mode first.

## 4. Connecting MyTraderBot
1. Enter https://mytraderbot.online/api/v1 and your read-only signal token in /setup.
2. For Live execution lifecycle sync (ORDER_FILLED / ENTRY_EXPIRED), store the scoped write:execution-events key with chmod 600 and set SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY_FILE in .env.
3. Open /system/troubleshooting to verify all 15 diagnostics before arming Live mode.
