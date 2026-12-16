# One-time setup on Windows PowerShell. Run from anywhere: .\bot\scripts\setup.ps1
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..\..")

py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium

if (-not (Test-Path .env)) { Copy-Item .env.example .env }
Write-Host "Done. Edit .env (TELEGRAM_BOT_TOKEN and ALLOWED_USER_ID), put cookies.json next to it, then run:"
Write-Host "  .\.venv\Scripts\Activate.ps1; python -m bot.src.main"
