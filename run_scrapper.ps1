# Ensure script stops on errors
$ErrorActionPreference = "Stop"

# 1. Create and activate virtual environment
if (!(Test-Path "venv")) {
    Write-Host "[SETUP] Creating Python virtual environment..." -ForegroundColor Cyan
    python -m venv venv
}

.\venv\Scripts\Activate.ps1

# 2. Install dependencies & Chromium
Write-Host "[SETUP] Checking requirements..." -ForegroundColor Cyan
pip install -r requirements.txt --quiet
playwright install chromium

# 3. Prompt for auction details
$month = Read-Host "Enter auction month (e.g. october)"
$year  = Read-Host "Enter auction year (e.g. 2025)"
$mode  = Read-Host "Retry failed lots only? (yes/no) [default: no]"

# 4. Build and run command
$argsList = @("scraper.py", "--month", $month, "--year", $year, "--min-delay", "6", "--max-delay", "12")

if ($mode -eq "yes" -or $mode -eq "y") {
    $argsList += "--retry-failed"
}

Write-Host "[RUN] Starting scraper..." -ForegroundColor Green
python @argsList