# Whisky Auctioneer Scraper

A resilient Python & Playwright scraper for collecting whisky auction lot data into CSV format. Built to handle WAF rate limits (`HTTP 403`/`429`) safely without bypassing access controls.

## Features
- **Persistent Browser Session:** Uses a local Chrome/Edge profile (`browser_profile/`) so authentication persists across runs without storing credentials in code.
- **WAF & Rate-Limit Protection:** Detects `HTTP 403`, `HTTP 429`, and security verification pages, pauses for a cooldown, and halts safely if access remains restricted.
- **Resumable & Duplicate-Free:** Loads existing `LOT` IDs on startup, flushes every row to `output/lots_data.csv` immediately, and skips completed lots automatically.
- **Failed-Lot Recovery:** Logs failed items to `output/failed_lots.csv` and supports `--retry-failed` to recover them later.

## Setup & Execution (Windows)

Run the PowerShell launcher from the project folder:
```powershell
.\run_scraper.ps1