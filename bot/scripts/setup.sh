#!/usr/bin/env bash
# One-time setup on Linux or macOS. Run from anywhere: bash bot/scripts/setup.sh
set -euo pipefail
cd "$(dirname "$0")/../.."

python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install chromium

if [ ! -f .env ]; then
    cp .env.example .env
fi
echo "Done. Edit .env (TELEGRAM_BOT_TOKEN and ALLOWED_USER_ID), put cookies.json next to it, then run:"
echo "  source .venv/bin/activate && python -m bot.src.main"
