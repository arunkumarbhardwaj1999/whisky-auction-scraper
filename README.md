# Whisky Auction Scraper

A Python + Playwright scraper that collects lot data from the
[Whisky Auctioneer](https://whiskyauctioneer.com/) online auctions and saves it to CSV.

It is built for **reliability, not speed**:

- visits pages **one at a time** with random pauses between requests
- **saves every lot immediately**, so nothing is lost if the run stops
- **resumes** an interrupted run where it stopped and **never creates duplicates**
- keeps a **list of failed lots** that you can retry later
- **stops safely** when the website refuses access (HTTP 403 / 429 / security check) instead
  of retrying again and again
- does **not** bypass CAPTCHAs or other access controls

Tested on Windows 10/11 with Python 3.12 and Playwright 1.40 – 1.65.

---

## Contents

1. [What data is collected](#1-what-data-is-collected)
2. [Requirements](#2-requirements)
3. [Installation](#3-installation)
4. [Quick start](#4-quick-start)
5. [All options](#5-all-options)
6. [Output files](#6-output-files)
7. [Resuming and retrying failed lots](#7-resuming-and-retrying-failed-lots)
8. [How access errors are handled](#8-how-access-errors-are-handled)
9. [Configuration (`config.json`)](#9-configuration-configjson)
10. [Project structure](#10-project-structure)
11. [Running the tests](#11-running-the-tests)
12. [Troubleshooting](#12-troubleshooting)
13. [Security and responsible use](#13-security-and-responsible-use)
14. [Background: what was fixed in this version](#14-background-what-was-fixed-in-this-version)

---

## 1. What data is collected

One CSV row per auction lot:

| CSV column | Meaning | Example |
|---|---|---|
| `sku` | Lot number | `8215099` or `8189005B` |
| `title` | Lot title | `Hanyu 1988 Ichiro's Malt Card Series - Ten of Spades` |
| `link` | Lot page URL | `https://whiskyauctioneer.com/whisky-lot/8215099/...` |
| `current_bid` | Current / winning bid, number only (**only when logged in**) | `1,200` |
| `first_img_url` | Thumbnail image URL | `https://assets.whiskyauctioneer.com/...jpg` |
| `abv` | Alcohol by volume | `46%`, `55.2-59.8%` (sets) |
| `size` | Bottle size | `70cl`, `3 x 70cl` (sets) |
| `close_date` | Auction closing date | `30 Nov 2026` |
| `description` | Lot description text | |
| `age` | Age statement | `50 year old` |
| `vintage` | Vintage / distillation year | `1988` |
| `cask_type` | Cask type | `American oak puncheon finish` |
| `region` | Region | `Speyside`, `Japan` |

If a lot page does not show a field (many lots have no description or cask type), the cell is
left **empty**. Values are never guessed.

---

## 2. Requirements

- Windows 10 or 11 (the Python script itself also runs on macOS/Linux)
- [Python 3.8 or newer](https://www.python.org/downloads/). During installation tick
  **"Add python.exe to PATH"**.
- About 500 MB of free disk space (Python packages + Chromium browser)
- Optional: a Whisky Auctioneer account. Without one, everything except `current_bid` is
  collected, because the site shows bids only to logged-in users.

---

## 3. Installation

```powershell
git clone https://github.com/arunkumarbhardwaj1999/whisky-auction-scraper.git
cd whisky-auction-scraper
```

(Or download the ZIP from GitHub and extract it.)

**Easiest: use the launcher.** On its first run it creates a virtual environment (`venv\`),
installs the Python packages and downloads Chromium. This takes 2–3 minutes.

```powershell
powershell -ExecutionPolicy Bypass -File .\run_whiskyauctioneer.ps1
```

You can also right-click `run_whiskyauctioneer.ps1` → **Run with PowerShell**.

**Manual installation** (any OS):

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m playwright install chromium
```

On macOS/Linux use `venv/bin/python` instead of `.\venv\Scripts\python.exe`.

---

## 4. Quick start

1. Start the launcher:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\run_whiskyauctioneer.ps1
   ```
2. Choose an option from the menu:
   ```
   1) Scrape an auction by month/year (resumes automatically)
   2) Scrape an auction by URL (e.g. special auctions)
   3) Retry lots in output\failed_lots.csv
   4) Remove duplicate rows from output\lots_data.csv
   ```
   For option 1, enter for example `november` and `2026`.
3. The launcher asks whether to limit the number of lots. For a first test enter `5`.
   Press Enter for no limit.
4. **A Chromium window opens. Log in to your Whisky Auctioneer account in that window.**
   The scraper notices the login and starts by itself. Your login is remembered in the
   `browser_profile\` folder, so next time it starts straight away.
5. Leave the window open while it works. Results appear in `output\lots_data.csv`.

> Do not close the browser window during a run. If you do, nothing is lost; just run the same
> command again and it resumes.

---

## 5. All options

Any options given to the launcher are passed straight to the Python script, so these two
commands do the same thing:

```powershell
powershell -ExecutionPolicy Bypass -File .\run_whiskyauctioneer.ps1 --month november --year 2026
.\venv\Scripts\python.exe login_whiskyauctioneer.py --month november --year 2026
```

More examples:

```powershell
# special auction by URL
.\venv\Scripts\python.exe login_whiskyauctioneer.py --auction-url https://whiskyauctioneer.com/whisky-auctions/kisetsu-seasons-japanese-whisky/lots

# retry only the lots that failed earlier
.\venv\Scripts\python.exe login_whiskyauctioneer.py --retry-failed

# short test run without logging in
.\venv\Scripts\python.exe login_whiskyauctioneer.py --month november --year 2026 --no-login --max-lots 5
```

| Option | What it does |
|---|---|
| `--month NAME --year YYYY` | Auction to scrape, e.g. `--month november --year 2026` |
| `--auction-url URL` | Scrape any auction by its URL instead of month/year |
| `--retry-failed` | Only retry the lots listed in `output/failed_lots.csv` |
| `--max-lots N` | Stop after N lots (useful for tests) |
| `--max-pages N` | Stop after N listing pages |
| `--start-page N` | Start at listing page N (1 = first page) |
| `--restart` | Read the auction listing from page 1 again. Lots already saved are still skipped. |
| `--min-delay S` / `--max-delay S` | Change the random pause between requests (seconds) |
| `--no-login` | Do not ask for a login. `current_bid` will be empty. |
| `--save-html` | Also save each lot page to `output/html/` (for checking and debugging) |
| `--use-proxy` | Use the single proxy written in `proxies.txt` (see below) |
| `--dedupe-csv` | Remove duplicate lots from the CSV (a `.bak` backup is made first) and exit |
| `--help` | Show all options |

**Proxy (optional):** create a file `proxies.txt` containing one line, e.g.
`http://host:port` or `http://user:password@host:port`, then add `--use-proxy`.
This file is excluded from Git.

**Speed:** about 10–12 seconds per lot with the default settings, roughly 300 lots per hour.
This is deliberately slow to avoid overloading the site and being blocked.

---

## 6. Output files

| File | Contents |
|---|---|
| `output/lots_data.csv` | The collected data (UTF-8, opens correctly in Excel). |
| `output/failed_lots.csv` | Lots that could not be read: reason, HTTP status, number of attempts, time. |
| `output/progress.json` | Which listing page each auction has reached (used for resuming). |
| `output/html/` | Saved lot pages, only when `--save-html` is used. |
| `logs/scrape_YYYYMMDD_HHMMSS.log` | Full log of each run. |
| `browser_profile/` | Browser session with your login cookies. **Private – never share it.** |

These folders are created automatically and are not stored in Git.

---

## 7. Resuming and retrying failed lots

- **Run interrupted** (window closed, Ctrl+C, power cut, access refused): run **the same
  command again**. Lots already in the CSV are skipped and the run continues from the listing
  page where it stopped.
- **Some lots failed:** they are listed in `output/failed_lots.csv` with the reason. Run
  `--retry-failed` (launcher option 3). Lots that succeed are added to the CSV and removed
  from the failed list. A failed lot is also retried automatically the next time its listing
  page is processed.
- **Pick up lots added later to an auction:** run with `--restart`. Existing rows are kept;
  only new lots are added.
- **Duplicate rows in an old CSV:** run `--dedupe-csv` (launcher option 4).

Exit codes (shown by the launcher): `0` finished · `1` stopped, see log · `2` access refused
(403 / security check) · `3` rate limited (429) · `4` not logged in · `130` interrupted.

---

## 8. How access errors are handled

The website uses a security service (bunny.net Shield). Sometimes it shows the page
**"Hold tight – Establishing a secure connection"** (HTTP 403). In a normal browser this
check finishes by itself after a few seconds.

| Situation | What the scraper does |
|---|---|
| Security check page | Waits up to 45 s without reloading. If the check finishes, it continues. If not, it **stops**. If the window shows a check that needs a person, you may complete it yourself. |
| HTTP 403 (access denied) | **Stops** immediately. Progress is saved. |
| HTTP 429 (too many requests) | Waits the time the site asks for (once, up to 5 minutes). If it happens again, it **stops**. |
| Timeout, network error, HTTP 5xx | Retries up to 3 times with growing pauses (20 s, 40 s, 80 s). |
| HTTP 404 (lot not found) | Records the lot as failed and continues. |
| 5 failed lots in a row | **Stops**, because something is wrong. |
| Logged out during a run | **Stops** (exit code 4). Run again and log in. |

After a stop because of 403/429, wait a while (an hour or more), then run the same command
again.

Each lot is also checked before it is saved: the lot number shown on the page must match the
requested lot, the page must have a title, and ABV/size values are checked for a sensible
format.

---

## 9. Configuration (`config.json`)

All settings are optional; delete a line to use the default.

| Setting | Default | Meaning |
|---|---|---|
| `min_delay`, `max_delay` | `4`, `9` | Random pause before each request (seconds) |
| `long_pause_every` | `25` | Take a longer break after this many requests |
| `long_pause_min`, `long_pause_max` | `30`, `75` | Length of the longer break (seconds) |
| `page_timeout` | `60` | Max seconds for a page to load |
| `content_timeout` | `20` | Max seconds to wait for the page content |
| `challenge_wait` | `45` | Max seconds to wait for the security check to finish |
| `transient_retries` | `3` | Retries for timeouts / network / 5xx errors |
| `retry_backoff` | `20` | First retry pause (doubles each time) |
| `max_retry_after` | `300` | Longest HTTP 429 wait accepted |
| `max_consecutive_failures` | `5` | Stop after this many failed lots in a row |
| `login_timeout` | `300` | Seconds to wait for you to log in |
| `browser_channel` | `null` | `null` = Playwright's Chromium, `"chrome"` = your installed Google Chrome, `"msedge"` = Edge |
| `profile_dir`, `output_dir`, `log_dir` | | Folder names |
| `csv_file`, `failed_file`, `progress_file` | | Output file names |

---

## 10. Project structure

```
whisky-auction-scraper/
├── login_whiskyauctioneer.py     # the scraper
├── run_whiskyauctioneer.ps1      # Windows launcher (setup + menu)
├── config.json                   # optional settings
├── requirements.txt              # Python dependencies
├── tests/
│   ├── test_error_handling.py    # offline tests (403/429/404/5xx/security page, CSV safety)
│   └── verify_against_html.py    # checks CSV values against saved lot pages
├── TEST_RESULTS.md               # results of the test runs
└── README.md
```

---

## 11. Running the tests

```powershell
# Offline tests: a local test server simulates 403 / 429 / 404 / 500 / security pages.
# Nothing is sent to the real website.
.\venv\Scripts\python.exe tests\test_error_handling.py

# Accuracy check: run the scraper with --save-html first, then compare every CSV value
# with the saved lot pages.
.\venv\Scripts\python.exe tests\verify_against_html.py
```

Latest results are in [TEST_RESULTS.md](TEST_RESULTS.md).

---

## 12. Troubleshooting

| Problem | Solution |
|---|---|
| "running scripts is disabled on this system" | Start the launcher with `powershell -ExecutionPolicy Bypass -File .\run_whiskyauctioneer.ps1` |
| "Python 3.8+ was not found" | Install Python from python.org and tick "Add python.exe to PATH", then open a new PowerShell window. |
| "Chromium is not installed" | `.\venv\Scripts\python.exe -m playwright install chromium` |
| "Could not start the browser" | Another scraper window is still open. Only one run can use the browser profile at a time. |
| "File is locked (open in Excel?)" | Close the CSV in Excel; the scraper waits and continues. |
| `current_bid` is empty | You are not logged in, or ran with `--no-login`. Run again and log in in the browser window. |
| Stops with "access refused" / exit code 2 | The site is refusing access. Wait an hour or more, then run the same command again. |
| "No lots found" | Check the month/year spelling, or use `--auction-url` with the auction's lots page. |
| Need a completely fresh start | Move or rename the `output` folder. (Delete `browser_profile` to also log out.) |

---

## 13. Security and responsible use

- **Passwords are never asked for or stored by the scraper.** You log in only in the
  browser window.
- `browser_profile/` contains your session cookies. Treat it like a password. It is excluded
  from Git (see `.gitignore`), together with `proxies.txt`, `output/` and `logs/`.
- Headless (invisible) mode is intentionally not offered. In headless mode the site's
  security check never completes.
- The scraper does not bypass CAPTCHAs, access controls or rate limits. It uses no
  fingerprint spoofing and no proxy rotation. Keep the default delays.
- Respect the website's terms of use and use the data responsibly.

---

## 14. Background: what was fixed in this version

This project started as an existing scraper that had begun failing with HTTP 403 errors and
inconsistent lot extraction. The investigation (December 2026) found:

**Root cause.** The site's security check page ("Hold tight – Establishing a secure
connection") is served with HTTP 403 and finishes by itself after a few seconds. In testing it
appeared on roughly 1 in 4 lot pages during a run. The old code:

1. read each page immediately after it started loading and never checked the HTTP status, so
   it read the security page instead of the lot and **saved an empty row**;
2. opened every lot in a new tab **with no delay**, a burst pattern that triggers the
   security check more often;
3. **deleted the saved login/session at the start of every run**, so every run started as an
   unknown visitor;
4. ignored errors and **never stopped**, continuing to request pages after being refused.

**Other bugs fixed:**

- `current_bid` was always `"0"`, because the old price selectors no longer exist.
- The output CSV was **deleted at the start of every run**, with no resume and no duplicate
  check.
- Pagination clicked "Next" and could re-read the same page, creating duplicate rows.
  Listing pages are now opened directly by URL (`?page=N`).
- Login detection was unreliable. It now uses the site's `user-logged-in` marker.
- The old launcher passed the password on the command line, but it was never used.
- Lot numbers with a letter suffix (e.g. `8189005B`), invisible characters in titles, and
  Windows console encoding crashes are now handled.
