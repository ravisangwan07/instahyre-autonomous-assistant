# Instahyre Autonomous Job Assistant

Automated product-role matching, JD-tailored resume upload, and Telegram evening briefing for Instahyre.

## Quick Start
```bash
cd instahyre-autonomous-assistant
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium
.venv/bin/python -m src.instahyre_worker --login-only
.venv/bin/python -m src.instahyre_worker --dry-run
```
