<#
  Whisky Auctioneer scraper - Windows launcher

  Start it with either:
    * Right-click this file > "Run with PowerShell"
    * powershell -ExecutionPolicy Bypass -File .\run_whiskyauctioneer.ps1

  With no arguments a small menu is shown. Any arguments are passed straight to
  the Python script, e.g.:
    powershell -ExecutionPolicy Bypass -File .\run_whiskyauctioneer.ps1 --month november --year 2026
    powershell -ExecutionPolicy Bypass -File .\run_whiskyauctioneer.ps1 --retry-failed

  No password is asked for here: you log in once in the browser window that opens,
  and the login is remembered in the browser_profile folder.
#>

$ErrorActionPreference = "Continue"
Set-Location -LiteralPath $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = "utf-8"
$interactive = ($args.Count -eq 0)

function Stop-Launcher([string]$message) {
    Write-Host ""
    Write-Host "[ERROR] $message" -ForegroundColor Red
    if ($interactive) { Read-Host "Press Enter to close" | Out-Null }
    exit 1
}

function Find-Python {
    # Prefer the Python launcher (py -3); fall back to python on PATH.
    # (The Microsoft Store "python" alias prints nothing, so check the version text.)
    $candidates = @(@{ Exe = "py"; Pre = @("-3") }, @{ Exe = "python"; Pre = @() })
    foreach ($c in $candidates) {
        if (Get-Command $c.Exe -ErrorAction SilentlyContinue) {
            $ver = & $c.Exe @($c.Pre + @("--version")) 2>&1 | Out-String
            if ($LASTEXITCODE -eq 0 -and $ver -match "Python 3\.(\d+)") {
                if ([int]$Matches[1] -ge 8) { return $c }
            }
        }
    }
    return $null
}

$venvPython = Join-Path $PSScriptRoot "venv\Scripts\python.exe"

# ---- 1. Virtual environment -------------------------------------------------
if (-not (Test-Path $venvPython)) {
    $py = Find-Python
    if (-not $py) { Stop-Launcher "Python 3.8+ was not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH') and run this again." }
    Write-Host "Creating virtual environment (venv)..." -ForegroundColor Cyan
    & $py.Exe @($py.Pre + @("-m", "venv", "venv"))
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPython)) { Stop-Launcher "Could not create the virtual environment." }
}

# ---- 2. Dependencies (only when requirements.txt changed) --------------------
$marker = Join-Path $PSScriptRoot "venv\.requirements.sha256"
$reqHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $PSScriptRoot "requirements.txt")).Hash
$installed = if (Test-Path $marker) { (Get-Content -LiteralPath $marker -Raw).Trim() } else { "" }
if ($installed -ne $reqHash) {
    Write-Host "Installing Python packages..." -ForegroundColor Cyan
    & $venvPython -m pip install --disable-pip-version-check -r requirements.txt
    if ($LASTEXITCODE -ne 0) { Stop-Launcher "pip install failed (see messages above)." }
    Write-Host "Installing the Chromium browser used by Playwright..." -ForegroundColor Cyan
    & $venvPython -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { Stop-Launcher "Playwright browser install failed (see messages above)." }
    Set-Content -LiteralPath $marker -Value $reqHash -Encoding Ascii
}

# ---- 3. What to run ----------------------------------------------------------
$pyArgs = @()
if (-not $interactive) {
    $pyArgs = $args
} else {
    Write-Host ""
    Write-Host "Whisky Auctioneer scraper" -ForegroundColor Green
    Write-Host "  1) Scrape an auction by month/year (resumes automatically)"
    Write-Host "  2) Scrape an auction by URL (e.g. special auctions)"
    Write-Host "  3) Retry lots in output\failed_lots.csv"
    Write-Host "  4) Remove duplicate rows from output\lots_data.csv"
    $choice = (Read-Host "Choose 1-4").Trim()
    switch ($choice) {
        "1" {
            $month = (Read-Host "Auction month (e.g. november)").Trim()
            $year = (Read-Host "Auction year (e.g. 2026)").Trim()
            if (-not $month -or -not $year) { Stop-Launcher "Month and year are required." }
            $pyArgs = @("--month", $month, "--year", $year)
        }
        "2" {
            $url = (Read-Host "Auction URL").Trim()
            if (-not $url) { Stop-Launcher "A URL is required." }
            $pyArgs = @("--auction-url", $url)
        }
        "3" { $pyArgs = @("--retry-failed") }
        "4" { $pyArgs = @("--dedupe-csv") }
        default { Stop-Launcher "Unknown choice '$choice'." }
    }
    if ($choice -in @("1", "2", "3")) {
        $limit = (Read-Host "Limit the number of lots for a test run? Enter a number, or press Enter for no limit").Trim()
        if ($limit -match '^\d+$' -and [int]$limit -gt 0) { $pyArgs += @("--max-lots", $limit) }
        if (Test-Path (Join-Path $PSScriptRoot "proxies.txt")) {
            $useProxy = (Read-Host "Use the proxy in proxies.txt? (y/N)").Trim().ToLower()
            if ($useProxy -in @("y", "yes")) { $pyArgs += "--use-proxy" }
        }
    }
}

# ---- 4. Run ----------------------------------------------------------------------
& $venvPython (Join-Path $PSScriptRoot "login_whiskyauctioneer.py") @pyArgs
$code = $LASTEXITCODE

Write-Host ""
switch ($code) {
    0   { Write-Host "Finished. Data: output\lots_data.csv   Failed lots: output\failed_lots.csv" -ForegroundColor Green }
    2   { Write-Host "Stopped: the website refused access (HTTP 403 / security check). Progress is saved. Wait a while, then run again to resume." -ForegroundColor Yellow }
    3   { Write-Host "Stopped: the website asked us to slow down (HTTP 429). Progress is saved. Wait a while, then run again to resume." -ForegroundColor Yellow }
    4   { Write-Host "Stopped: not logged in. Run again and log in in the browser window. Progress is saved." -ForegroundColor Yellow }
    130 { Write-Host "Interrupted. Progress is saved; run again to resume." -ForegroundColor Yellow }
    default { Write-Host "Stopped with exit code $code - see the log in the logs folder." -ForegroundColor Yellow }
}
if ($interactive) { Read-Host "Press Enter to close" | Out-Null }
exit $code
