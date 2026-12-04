# Test results – 1 Dec 2026, Windows 10 Pro (19045), Python 3.12.5

Tested with Playwright 1.40.0 (system install) and Playwright 1.65.2 (fresh venv created by
`run_whiskyauctioneer.ps1`). Auction tested: **November 2026** (closed auction).

## 1. Root-cause confirmation (live site)

| Test | Result |
|---|---|
| Headless Chromium → home page | **HTTP 403**, page title "Establishing a secure connection", body "Hold tight … Performance & security by bunny.net". Never resolves. |
| Visible Chromium → auctions page | Real page in ~1 s; cookie `bunny_shield_id_…` set. |
| 22 lot pages, one tab, 4–9 s delays | Security page appeared **5 times** mid-run (≈1 in 4 lots). Each finished by itself in 6–9 s and the real lot page loaded. |

The original script read the page immediately after `domcontentloaded` and ignored the HTTP
status. On those 5 lots it would have written empty rows. That matches the reported
"intermittent 403, some lots work and others fail".

## 2. Live extraction runs

| Run | Result |
|---|---|
| 6 lots, fresh CSV | 5 saved, 1 failed (lot `8189005B`: suffix bug, found and fixed) → logged in `failed_lots.csv` |
| `--retry-failed` | `8189005B` saved and removed from the failed list |
| Re-run same auction (resume) | 6 saved lots skipped, 4 new lots added, no duplicates |
| `--max-pages 1` | Rest of listing page 1 done: 22 saved, 0 failed; `progress.json` → next page 2 |
| Via launcher (new venv) | Resumed automatically at listing page 2 (`?page=1`), 2 lots saved, exit code 0 |

**Total: 34 lots in `output/lots_data.csv`, 0 duplicates, 0 failed.**

## 3. Accuracy check against the source pages

`tests/verify_against_html.py` re-parses every saved lot page (`output/html/<LOT>.html`) with
Python's HTML parser, independently of the scraper, and checks every non-empty CSV value:

```
CSV rows: 34 | duplicate lot numbers: 0
Rows checked against saved page HTML: 34 | rows fully matching: 34
Non-empty values: title=34, abv=33, size=34, close_date=34, description=12, age=25,
vintage=21, cask_type=22, region=34, first_img_url=34, current_bid=0
```

Empty values were checked by hand on sample pages. For example, lot 5295380 (Macallan Red
Collection 78 YO) has no description block on the site. Fields the site does not show are
left empty.

## 4. Safety logic (offline, `tests/test_error_handling.py`): 17/17 passed

* HTTP 403 → stop after exactly 1 request
* Security page that never finishes → waits 45 s (6 s in the test), no reloads, then stop
* Security page that finishes by itself → continues
* HTTP 429 → waits `Retry-After` once; a second 429 → stop
* HTTP 500 → retried with backoff; HTTP 404 → lot marked failed, run continues
* CSV: reload/resume, append after a crash-truncated line, `--dedupe-csv`, failed-list
  persistence, progress persistence

## 5. Second review (fixes after the first test round)

* **Race condition fixed.** The security page (HTTP 403) can replace itself before the page
  is checked. The old logic then saw the 403 and wrongly stopped. Navigation now judges the
  page that is actually showing, using the status of the latest main-document response.
  New tests cover "replaces itself instantly" (continues) and "finishes into a real 403"
  (stops).
* After the security check finishes, the real page's HTTP status is now checked. Before,
  success was assumed.
* Closing the browser window, the page changing while it is read, or a CSV locked by Excel
  now stop cleanly with a message instead of a traceback. Saved data is unaffected.
* ABV/size validation now also accepts `86.8 US proof`, `4/5 quart` and `Full size`.
* Re-tested: offline **19/19** checks on Playwright 1.40 and 1.65.2. Live run of 8 more lots:
  8 saved, 1 security page passed automatically. **42/42 CSV rows match their source pages**,
  with 0 duplicates. `pyflakes` reports no problems.

## 6. Not yet verified (needs a logged-in account)

* **CURRENT BID.** The site shows bids only to logged-in users, so all test runs were
  `--no-login` and `current_bid` is empty. The extractor looks for a currency amount in
  the bid widgets (`div.bid__stat--text` etc.) on the lot page and the listing card. Please
  check this column after your first logged-in run.
* **Login detection.** It uses the site's `user-logged-in` body class, which I confirmed
  exists logged out (`user-logged-out`). The full manual-login flow needs a real account.
* **Live-auction close date.** No auction is live today (December starts 18 Dec). Closed lots
  give e.g. `30 Nov 2026`. Live lots are matched by the labels Closes/Ends/Closing.
