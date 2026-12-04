"""
Whisky Auctioneer lot scraper (Playwright / Chromium, sequential, resumable).

What it does
------------
* Opens a *visible* Chromium window with a persistent browser profile
  (``browser_profile/``) so the login and the site's security cookie survive
  between runs. You log in by hand once; later runs reuse the session.
* Walks the auction listing pages (``.../lots?page=N``) and visits every lot
  page one at a time, with configurable random delays between requests.
* Saves each lot to ``output/lots_data.csv`` the moment it has been extracted
  and validated. Existing rows are never deleted; lots already in the CSV are
  skipped (de-duplicated by lot number / SKU).
* Records lots that could not be extracted in ``output/failed_lots.csv`` and
  can retry just those later (``--retry-failed``).
* Remembers which listing page it reached (``output/progress.json``) so an
  interrupted run carries on where it stopped.
* Detects HTTP 403 / 429 / the "Hold tight - Establishing a secure connection"
  security page. It waits (without re-requesting) for the site's own browser
  check to finish, and if it does not, it saves progress and STOPS. It never
  tries to bypass a CAPTCHA or other access control.

Run ``python login_whiskyauctioneer.py --help`` for all options; see README.md.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import random
import re
import shutil
import sys
import time
from datetime import datetime
from typing import Dict, List, Optional
from urllib.parse import urljoin, urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright

BASE_URL = "https://whiskyauctioneer.com"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config.json")

# CSV column names are unchanged from the original script so existing CSV files
# can be appended to. Mapping to the requested fields:
#   sku=LOT, title=TITLE, link=URL, current_bid=CURRENT BID,
#   first_img_url=THUMBNAIL URL, abv=ABV, size=SIZE, close_date=CLOSE DATE,
#   description=DESCRIPTION, age=AGE, vintage=VINTAGE, cask_type=CASK TYPE,
#   region=REGION
FIELDNAMES = [
    "sku", "title", "link", "current_bid", "first_img_url", "abv", "size",
    "close_date", "description", "age", "vintage", "cask_type", "region",
]
FAILED_FIELDNAMES = [
    "sku", "link", "reason", "http_status", "attempts", "last_attempt",
    "auction_url", "listing_page", "title", "current_bid", "first_img_url",
    "abv_preview", "size_preview",
]

DEFAULT_CONFIG = {
    "profile_dir": "browser_profile",   # persistent Chromium profile (login + cookies)
    "output_dir": "output",
    "csv_file": "lots_data.csv",
    "failed_file": "failed_lots.csv",
    "progress_file": "progress.json",
    "log_dir": "logs",
    "min_delay": 4.0,                   # seconds between page requests (random in range)
    "max_delay": 9.0,
    "long_pause_every": 25,             # after this many requests take a longer break
    "long_pause_min": 30.0,
    "long_pause_max": 75.0,
    "page_timeout": 60,                 # seconds for a page to load
    "content_timeout": 20,              # seconds to wait for the expected content
    "challenge_wait": 45,               # seconds to let the security check finish by itself
    "transient_retries": 3,             # retries for timeouts / 5xx / network errors
    "retry_backoff": 20,                # first retry wait in seconds (doubles each retry)
    "max_retry_after": 300,             # longest HTTP 429 Retry-After we are willing to wait once
    "max_consecutive_failures": 5,      # stop if this many lots in a row fail
    "login_timeout": 300,               # seconds to wait for a manual login
    "browser_channel": None,            # None = Playwright Chromium; "chrome" / "msedge" to use an installed browser
    "proxy_file": "proxies.txt",        # used only with --use-proxy
}

log = logging.getLogger("whisky")


# --------------------------------------------------------------------------- #
# Errors that control the run
# --------------------------------------------------------------------------- #
class StopRun(Exception):
    """Base class: the run must stop (progress is already saved)."""
    exit_code = 1


class AccessBlocked(StopRun):
    """HTTP 403 or a security verification that did not complete."""
    exit_code = 2

    def __init__(self, reason: str, status: Optional[int] = None):
        super().__init__(reason)
        self.status = status


class RateLimited(StopRun):
    """HTTP 429 that persisted after waiting."""
    exit_code = 3

    def __init__(self, reason: str, status: Optional[int] = 429):
        super().__init__(reason)
        self.status = status


class SessionProblem(StopRun):
    """Not logged in / logged out during the run."""
    exit_code = 4


class LotError(Exception):
    """This lot failed, but the run can continue with the next one."""

    def __init__(self, reason: str, status: Optional[int] = None):
        super().__init__(reason)
        self.status = status


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
ZERO_WIDTH = re.compile(r"[​‌‍⁠﻿]")


def clean(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    text = ZERO_WIDTH.sub("", text).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n[ \n]*", "\n", text)
    text = text.strip()
    return text or None


def parse_amount(text: Optional[str]) -> Optional[str]:
    """'£1,200' -> '1,200'; '€85.50' -> '85.50'. Returns None if no amount."""
    if not text:
        return None
    m = re.search(r"[£€$]\s*(\d[\d,]*(?:\.\d{1,2})?)", text)
    if not m:
        m = re.search(r"(\d[\d,]*(?:\.\d{1,2})?)", text)
    return m.group(1) if m else None


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def atomic_write_text(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    retry_on_lock(lambda: os.replace(tmp, path), path)


def retry_on_lock(action, path: str, attempts: int = 30):
    """Windows: a CSV open in Excel is locked. Wait for it instead of crashing."""
    for i in range(attempts):
        try:
            return action()
        except PermissionError:
            if i == 0:
                log.warning("File is locked (open in Excel?): %s - close it; retrying for 60s...", path)
            time.sleep(2)
    return action()


def build_lots_url(month: str, year: str) -> str:
    return f"{BASE_URL}/whisky-auctions/{month.strip().lower()}-{year.strip()}-auction/lots"


def normalise_auction_url(url: str) -> str:
    url = url.strip().split("#")[0].split("?")[0].rstrip("/")
    if not url.startswith("http"):
        url = urljoin(BASE_URL, url)
    if not url.endswith("/lots"):
        url += "/lots"
    return url


def auction_key(auction_url: str) -> str:
    return urlparse(auction_url).path.strip("/")


# --------------------------------------------------------------------------- #
# Storage: results CSV, failed-lots CSV, progress file
# --------------------------------------------------------------------------- #
class ResultsCsv:
    """Append-only CSV of extracted lots, de-duplicated by SKU."""

    def __init__(self, path: str):
        self.path = path
        self.fieldnames = list(FIELDNAMES)
        self.skus: set = set()
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                header = reader.fieldnames or []
                missing = [c for c in FIELDNAMES if c not in header]
                if missing:
                    raise SystemExit(
                        f"[ERROR] {path} has an unexpected header (missing {missing}). "
                        "Rename or move that file and run again - it will not be modified.")
                self.fieldnames = header
                dupes = 0
                for row in reader:
                    sku = (row.get("sku") or "").strip().lstrip("#")
                    if not sku:
                        continue
                    if sku in self.skus:
                        dupes += 1
                    self.skus.add(sku)
            log.info("Loaded %d existing lots from %s", len(self.skus), path)
            if dupes:
                log.warning("%s already contains %d duplicate rows (from earlier runs). "
                            "Run with --dedupe-csv to clean them up.", path, dupes)

    def __contains__(self, sku: str) -> bool:
        return sku in self.skus

    def add(self, row: Dict[str, Optional[str]]) -> None:
        def _write():
            new_file = not os.path.isfile(self.path) or os.path.getsize(self.path) == 0
            if not new_file:
                # Guard against a previous hard crash that left a half-written line.
                with open(self.path, "rb") as fb:
                    fb.seek(-1, os.SEEK_END)
                    needs_newline = fb.read(1) not in (b"\n", b"\r")
            else:
                needs_newline = False
            with open(self.path, "a", encoding="utf-8-sig" if new_file else "utf-8", newline="") as f:
                if needs_newline:
                    f.write("\r\n")
                writer = csv.DictWriter(f, fieldnames=self.fieldnames, extrasaction="ignore")
                if new_file:
                    writer.writeheader()
                writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
                f.flush()
                os.fsync(f.fileno())

        retry_on_lock(_write, self.path)
        self.skus.add(row["sku"])

    @staticmethod
    def dedupe(path: str) -> None:
        if not os.path.isfile(path):
            log.info("Nothing to de-duplicate: %s does not exist", path)
            return
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            header = reader.fieldnames or FIELDNAMES
            rows = list(reader)
        seen, kept = set(), []
        for row in rows:
            sku = (row.get("sku") or "").strip().lstrip("#")
            if sku and sku in seen:
                continue
            seen.add(sku)
            kept.append(row)
        backup = f"{path}.{datetime.now():%Y%m%d_%H%M%S}.bak"
        shutil.copy2(path, backup)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=header)
            writer.writeheader()
            writer.writerows(kept)
        retry_on_lock(lambda: os.replace(tmp, path), path)
        log.info("De-duplicated %s: %d rows -> %d rows (backup: %s)", path, len(rows), len(kept), backup)


class FailedLots:
    """Small CSV of lots that need another attempt. Rewritten atomically on change."""

    def __init__(self, path: str, done_skus: set):
        self.path = path
        self.rows: Dict[str, Dict[str, str]] = {}
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            dropped = 0
            with open(path, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    sku = (row.get("sku") or "").strip()
                    if sku and sku not in done_skus:
                        self.rows[sku] = row
                    else:
                        dropped += 1
            if dropped:  # rewrite only when lots were recovered meanwhile
                self._save()

    def __len__(self) -> int:
        return len(self.rows)

    def record(self, lot: Dict, reason: str, status: Optional[int], auction_url: str = "",
               listing_page: Optional[int] = None) -> None:
        old = self.rows.get(lot["sku"], {})
        attempts = int(old.get("attempts") or 0) + 1
        self.rows[lot["sku"]] = {
            "sku": lot["sku"], "link": lot.get("link") or "", "reason": reason[:300],
            "http_status": "" if status is None else str(status), "attempts": str(attempts),
            "last_attempt": now_iso(),
            "auction_url": auction_url or old.get("auction_url", ""),
            "listing_page": "" if listing_page is None else str(listing_page),
            "title": lot.get("title") or "", "current_bid": lot.get("current_bid") or "",
            "first_img_url": lot.get("first_img_url") or "",
            "abv_preview": lot.get("abv_preview") or "", "size_preview": lot.get("size_preview") or "",
        }
        self._save()

    def remove(self, sku: str) -> None:
        if self.rows.pop(sku, None) is not None:
            self._save()

    def _save(self) -> None:
        import io
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=FAILED_FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(self.rows.values())
        atomic_write_text(self.path, "﻿" + buf.getvalue())


class Progress:
    def __init__(self, path: str):
        self.path = path
        self.data: Dict[str, Dict] = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self.data = json.load(f)
            except (OSError, ValueError):
                log.warning("Could not read %s - starting page tracking from scratch", path)

    def get(self, key: str) -> Dict:
        return self.data.get(key, {"next_page": 0, "complete": False})

    def update(self, key: str, next_page: int, complete: bool) -> None:
        self.data[key] = {"next_page": next_page, "complete": complete, "updated": now_iso()}
        atomic_write_text(self.path, json.dumps(self.data, indent=2))

    def reset(self, key: str) -> None:
        if key in self.data:
            del self.data[key]
            atomic_write_text(self.path, json.dumps(self.data, indent=2))


# --------------------------------------------------------------------------- #
# Browser / navigation
# --------------------------------------------------------------------------- #
class Pacer:
    """Polite, randomised delays between page requests."""

    def __init__(self, cfg: Dict):
        self.cfg = cfg
        self.count = 0

    async def wait(self) -> None:
        self.count += 1
        if self.count == 1:
            return
        every = int(self.cfg["long_pause_every"] or 0)
        if every and self.count % every == 0:
            pause = random.uniform(self.cfg["long_pause_min"], self.cfg["long_pause_max"])
            log.info("Taking a longer break (%.0fs) after %d requests...", pause, self.count - 1)
        else:
            pause = random.uniform(self.cfg["min_delay"], self.cfg["max_delay"])
        await asyncio.sleep(pause)


async def is_security_page(page) -> Optional[bool]:
    """True = security verification page, False = normal page, None = page busy navigating."""
    try:
        title = (await page.title()).lower()
        body = (await page.evaluate(
            "() => document.body ? document.body.innerText.slice(0, 3000) : ''")).lower()
    except PlaywrightError:
        return None
    if "establishing a secure connection" in title:
        return True
    if "hold tight" in body and "secure connection" in body:
        return True
    if "checking your browser" in body or "verify you are human" in body:
        return True
    return False


async def settled_security_state(page, tries: int = 8) -> Optional[bool]:
    """Like is_security_page, but rides out the moment the page is replacing itself."""
    for _ in range(tries):
        state = await is_security_page(page)
        if state is not None:
            return state
        await asyncio.sleep(0.75)
    return None


async def has_selector(page, selector: str) -> bool:
    try:
        return await page.query_selector(selector) is not None
    except PlaywrightError:
        return False


async def wait_for_security_check(page, cfg: Dict) -> bool:
    """Let the site's own browser check finish. No reloads, no new requests from us."""
    log.warning("Security verification page shown. Waiting up to %ss for it to complete "
                "(if a check appears in the browser window you may complete it yourself)...",
                cfg["challenge_wait"])
    deadline = time.monotonic() + cfg["challenge_wait"]
    while time.monotonic() < deadline:
        await asyncio.sleep(1.5)
        if await is_security_page(page) is False:
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=cfg["page_timeout"] * 1000)
            except PlaywrightError:
                pass
            # confirm it is still the real page a moment later (no second check page)
            await asyncio.sleep(0.5)
            if await settled_security_state(page) is False:
                log.info("Security verification completed.")
                return True
    return False


def is_browser_closed_error(e: Exception) -> bool:
    msg = str(e).lower()
    return ("target page, context or browser has been closed" in msg or "browser has been closed" in msg
            or "target closed" in msg or "connection closed" in msg)


async def navigate(page, url: str, cfg: Dict, expect: str, referer: Optional[str] = None) -> int:
    """
    Load `url` and make sure the real page (containing `expect`) is shown.
    Returns the HTTP status. Raises LotError / AccessBlocked / RateLimited / StopRun.
    """
    # HTTP status of the most recent main-document response. After the security page
    # finishes it loads the real page by itself; this tells us that page's status.
    doc: Dict[str, Optional[object]] = {"status": None, "retry_after": None}

    def on_response(r):
        try:
            if r.request.is_navigation_request() and r.frame == page.main_frame:
                doc["status"] = r.status
                doc["retry_after"] = r.headers.get("retry-after")
        except Exception:
            pass

    page.on("response", on_response)
    try:
        return await _navigate(page, url, cfg, expect, referer, doc)
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass


async def _navigate(page, url, cfg, expect, referer, doc) -> int:
    transient_attempt = 0
    waited_429 = False
    while True:
        status: Optional[int] = None
        retry_after: Optional[str] = None
        problem: Optional[str] = None
        try:
            resp = await page.goto(url, wait_until="domcontentloaded",
                                   timeout=cfg["page_timeout"] * 1000, referer=referer)
            if resp is not None:
                status = resp.status
                retry_after = resp.headers.get("retry-after")
        except PlaywrightTimeout:
            problem = "page load timeout"
        except PlaywrightError as e:
            if is_browser_closed_error(e):
                raise
            problem = f"navigation error: {str(e).splitlines()[0]}"

        if problem is None:
            security = await settled_security_state(page)
            if isinstance(doc["status"], int):
                # Judge the page that is actually showing now, not the first response:
                # the security page (HTTP 403) may already have replaced itself.
                status = doc["status"]
                retry_after = doc["retry_after"]
            if security is None and status in (401, 403):
                security = True   # page still replacing itself after a 403: treat as the check
            if security:
                if not await wait_for_security_check(page, cfg):
                    raise AccessBlocked(
                        f"security verification did not complete within {cfg['challenge_wait']}s", status)
                status = doc["status"] if isinstance(doc["status"], int) else 200
                retry_after = doc["retry_after"]
                if status in (401, 403):
                    # the check finished, but the real page itself is refused
                    if await settled_security_state(page) is False:
                        raise AccessBlocked(f"HTTP {status} access denied (after security check)", status)
                    status = 200

            if status == 429:
                wait = cfg["max_retry_after"] + 1
                if retry_after and str(retry_after).strip().isdigit():
                    wait = int(str(retry_after).strip())
                elif not retry_after:
                    wait = 120
                if waited_429 or wait > cfg["max_retry_after"]:
                    raise RateLimited(f"HTTP 429 Too Many Requests (Retry-After: {retry_after})")
                log.warning("HTTP 429 Too Many Requests - waiting %ss once before trying again", wait)
                waited_429 = True
                await asyncio.sleep(wait)
                continue
            if status in (401, 403):
                raise AccessBlocked(f"HTTP {status} access denied", status)
            if status in (404, 410):
                raise LotError(f"HTTP {status} page not found", status)
            if status is not None and status >= 500:
                problem = f"HTTP {status} server error"
            else:
                try:
                    await page.wait_for_selector(expect, timeout=cfg["content_timeout"] * 1000,
                                                 state="attached")
                    return status or 200
                except PlaywrightTimeout:
                    if await settled_security_state(page):
                        if await wait_for_security_check(page, cfg):
                            if await has_selector(page, expect):
                                return 200
                        else:
                            raise AccessBlocked("security verification did not complete", status)
                    problem = f"expected content ({expect}) not found (HTTP {status})"
                except PlaywrightError as e:
                    if is_browser_closed_error(e):
                        raise
                    problem = f"page changed while loading: {str(e).splitlines()[0]}"

        transient_attempt += 1
        if transient_attempt > cfg["transient_retries"]:
            raise LotError(problem, status)
        wait = cfg["retry_backoff"] * (2 ** (transient_attempt - 1))
        log.warning("%s - retry %d/%d in %ss", problem, transient_attempt, cfg["transient_retries"], wait)
        await asyncio.sleep(wait)


async def is_logged_in(page) -> Optional[bool]:
    try:
        return await page.evaluate("""() => {
            const b = document.body;
            if (!b) return null;
            if (b.classList.contains('user-logged-in')) return true;
            if (b.classList.contains('user-logged-out')) return false;
            return !!document.querySelector('a[href*="/user/logout"]');
        }""")
    except PlaywrightError:
        return None


async def ensure_login(context, page, cfg: Dict, pacer: Pacer, anonymous: bool) -> bool:
    await pacer.wait()
    await navigate(page, BASE_URL + "/", cfg, expect="body")
    if await is_logged_in(page):
        log.info("Already logged in (session restored from the browser profile).")
        return True
    if anonymous:
        log.warning("Running WITHOUT login (--no-login): current bids are only shown to "
                    "logged-in users, so CURRENT BID will be empty.")
        return False

    print("\n" + "=" * 64)
    print(" ACTION REQUIRED: log in to Whisky Auctioneer in the browser window.")
    print(" The scraper continues automatically once you are logged in.")
    print(f" (Waiting up to {cfg['login_timeout']} seconds. Your login is remembered")
    print("  in the browser profile, so this is normally needed only once.)")
    print("=" * 64 + "\n", flush=True)

    deadline = time.monotonic() + cfg["login_timeout"]
    while time.monotonic() < deadline:
        await asyncio.sleep(2)
        if not context.pages:
            raise SessionProblem("The browser window was closed before logging in.")
        for p in context.pages:
            if await is_logged_in(p):
                log.info("Login detected.")
                await asyncio.sleep(2)
                return True
    raise SessionProblem("Login was not completed in time. Run again and log in in the browser window.")


async def launch_browser(p, cfg: Dict, use_proxy: bool):
    kwargs = dict(
        user_data_dir=os.path.join(SCRIPT_DIR, cfg["profile_dir"]),
        headless=False,  # the site's security check does not pass in headless mode
        viewport={"width": 1280, "height": 800},
        locale="en-GB",
    )
    if cfg.get("browser_channel"):
        kwargs["channel"] = cfg["browser_channel"]
    if use_proxy:
        kwargs["proxy"] = read_proxy(os.path.join(SCRIPT_DIR, cfg["proxy_file"]))
        log.info("Using proxy %s", kwargs["proxy"]["server"])
    try:
        return await p.chromium.launch_persistent_context(**kwargs)
    except PlaywrightError as e:
        msg = str(e).splitlines()[0]
        if "Executable doesn't exist" in str(e):
            raise SystemExit("[ERROR] Chromium is not installed. Run:  python -m playwright install chromium")
        raise SystemExit(f"[ERROR] Could not start the browser: {msg}\n"
                         "Is another scraper window still open? Only one run can use the "
                         "browser profile at a time.")


def read_proxy(path: str) -> Dict[str, str]:
    """proxies.txt: one line like  http://host:port  or  http://user:pass@host:port"""
    if not os.path.isfile(path):
        raise SystemExit(f"[ERROR] --use-proxy given but {path} does not exist")
    with open(path, "r", encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        raise SystemExit(f"[ERROR] {path} is empty")
    u = urlparse(lines[0] if "://" in lines[0] else "http://" + lines[0])
    if not u.hostname or not u.port:
        raise SystemExit(f"[ERROR] Could not read a proxy from {path}. Expected http://host:port")
    proxy = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        proxy["username"] = u.username
        proxy["password"] = u.password or ""
    return proxy


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
LISTING_JS = r"""
() => [...document.querySelectorAll('div.lot-teaser')].map(card => {
  const q = s => card.querySelector(s);
  const txt = e => e ? (e.innerText || e.textContent || '') : null;
  const skuEl = q('div.sku');
  const a = q('h3.teaser-title a');
  const img = q('div.teaser-image img.img-fluid') || q('div.teaser-image > a img') || q('div.teaser-image img');
  // Current bid is only rendered for logged-in users. Prefer elements that show a currency amount.
  let bid = null;
  for (const s of ['div.bid__stat--text', '[class*="bid__stat"]', '.bid-amount', '.current-bid',
                   '.winning-bid', '.hammer-price', 'p.price', '.price']) {
    for (const e of card.querySelectorAll(s)) {
      const t = txt(e);
      if (t && /[£€$]\s*\d/.test(t)) { bid = t; break; }
    }
    if (bid) break;
  }
  if (!bid) { const e = q('div.bid__stat--text'); if (e && /\d/.test(txt(e))) bid = txt(e); }
  return {
    sku: skuEl ? txt(skuEl) : null,
    title: a ? txt(a) : null,
    href: a ? a.getAttribute('href') : null,
    bid_text: bid,
    img: img ? (img.getAttribute('src') || img.getAttribute('data-src')) : null,
    abv: txt(q('.attributes-stats__item--abv')),
    size: txt(q('.attributes-stats__item--size')),
  };
})
"""

LOT_JS = r"""
() => {
  const root = document.querySelector('.lot-full') || document.querySelector('article') || document;
  const txt = e => e ? (e.innerText || e.textContent || '') : null;
  const first = sel => root.querySelector(sel);
  const fieldItems = name => [...root.querySelectorAll(`.field--name-field-${name} .field__item`)].map(txt);
  const iconValue = label => {
    const e = root.querySelector(`.field-icon[data-bs-content="${label}"]`);
    if (!e) return null;
    const lines = txt(e).split('\n').map(s => s.trim()).filter(Boolean);
    return lines.length ? lines[lines.length - 1] : null;
  };

  // Lot number shown on the page (used to validate we are on the right lot)
  let pageSku = null;
  const hidden = root.querySelector('h1.page-title span.hidden');
  if (hidden) pageSku = (hidden.textContent || '').trim();
  if (!pageSku) {
    const hdr = root.querySelector('.product-header');
    const m = hdr && (hdr.textContent || '').match(/#\s*(\d{4,})/);
    if (m) pageSku = m[1];
  }

  let title = null;
  const h1 = root.querySelector('h1.page-title');
  if (h1) { const c = h1.cloneNode(true); c.querySelectorAll('.hidden').forEach(x => x.remove()); title = c.textContent; }

  // Closing date: label "Closed" for finished auctions, "Closes"/"Ends" etc. for live ones.
  let closeDate = null, closeLabel = null;
  for (const box of document.querySelectorAll('.auction-info > div')) {
    const lab = box.querySelector('.field__label');
    if (!lab) continue;
    const l = (lab.textContent || '').trim();
    if (!/^(closed|closes|closing|ends|ending|end date|close date|auction ends)/i.test(l)) continue;
    const t = box.querySelector('time[datetime]');
    const kids = [...box.children];
    const valueEl = kids.length > 1 ? kids[kids.length - 1] : null;
    closeDate = t ? (t.textContent.trim() || t.getAttribute('datetime')) : txt(valueEl);
    closeLabel = l;
    break;
  }

  let bid = null;
  for (const s of ['div.bid__stat--text', '[class*="bid__stat"]', '.current-bid', '.winning-bid',
                   '.hammer-price', '.bid-amount']) {
    for (const e of root.querySelectorAll(s)) {
      if (e.closest('.offcanvas, .modal')) continue;
      const t = txt(e);
      if (t && /[£€$]\s*\d/.test(t)) { bid = t; break; }
    }
    if (bid) break;
  }

  const descEl = first('.lot-details .field--name-body.field__item') || first('.lot-details .field--name-body');
  const ogDesc = document.querySelector('meta[property="og:description"]');
  const img = first('.lot-images img.img-fluid') || first('.field--name-field-media-image img') ||
              first('img.img-fluid[src*="assets.whiskyauctioneer.com"]');

  return {
    loggedIn: document.body.classList.contains('user-logged-in'),
    isLotPage: !!document.querySelector('.lot-full, body.page--product'),
    pageSku, title,
    abv: iconValue('ABV'),
    size: iconValue('Size'),
    closeDate, closeLabel,
    bid_text: bid,
    description: descEl ? txt(descEl) : (ogDesc ? ogDesc.getAttribute('content') : null),
    age: fieldItems('age')[0] || iconValue('Age'),
    vintage: fieldItems('vintage')[0] || iconValue('Vintage') || iconValue('Distilled'),
    cask_type: fieldItems('cask-type')[0] || iconValue('Cask type'),
    region: [...new Set(fieldItems('region').map(s => (s || '').trim()).filter(Boolean))].join(', ') || null,
    img: img ? (img.getAttribute('src') || img.getAttribute('data-src')) : null,
  };
}
"""


async def extract_lots_from_page(page) -> List[Dict]:
    lots = []
    for raw in await page.evaluate(LISTING_JS):
        sku = clean(raw.get("sku"))
        sku = sku.lstrip("#").strip() if sku else None
        href = raw.get("href")
        if not href:
            continue
        # Lot numbers are usually digits but can carry a suffix, e.g. 8189005B.
        if not sku or not re.fullmatch(r"\d+[A-Za-z0-9]*", sku):
            m = re.search(r"/whisky-lot/(\d+[A-Za-z0-9]*)/", href)
            if not m:
                continue
            sku = m.group(1).upper()
        lots.append({
            "sku": sku,
            "title": clean(raw.get("title")),
            "link": urljoin(BASE_URL, href),
            "current_bid": parse_amount(raw.get("bid_text")),
            "first_img_url": urljoin(BASE_URL, raw["img"]) if raw.get("img") else None,
            "abv_preview": clean(raw.get("abv")),
            "size_preview": clean(raw.get("size")),
        })
    return lots


# Single bottles ("46%", "70cl") and sets ("55.2-59.8%", "3 x 70cl") are both valid.
# Old US bottles use "86.8 US proof" and "4/5 quart"; some lots just say "Full size".
ABV_RE = re.compile(r"^(\d{1,2}(\.\d+)?%?(\s*[-–/&]\s*\d{1,2}(\.\d+)?)?\s*%|\d{1,3}(\.\d+)?\s*(us\s*|uk\s*)?proof)$", re.I)
SIZE_RE = re.compile(r"^((\d+\s*x\s*)?\d+(\.\d+)?\s*(ml|cl|l|ltr|litre|liter|litres|liters)\b"
                     r"|(\d+\s*x\s*)?(\d+/\d+|\d+(\.\d+)?)\s*(quart|pint|gallon|fl\.?\s*oz)|full size|miniature)", re.I)


async def extract_lot_details(page, lot: Dict, cfg: Dict, pacer: Pacer, need_login: bool,
                              html_dir: Optional[str] = None, referer: Optional[str] = None) -> Dict:
    """Open one lot page, extract and validate its fields. Returns a CSV row."""
    await pacer.wait()
    await navigate(page, lot["link"], cfg, expect="h1.page-title", referer=referer)
    try:
        d = await page.evaluate(LOT_JS)
        html_text = await page.content() if html_dir else None
    except PlaywrightError as e:
        if is_browser_closed_error(e):
            raise
        raise LotError(f"page changed while reading it: {str(e).splitlines()[0]}")

    if html_dir:
        os.makedirs(html_dir, exist_ok=True)
        with open(os.path.join(html_dir, f"{lot['sku']}.html"), "w", encoding="utf-8") as f:
            f.write(html_text)

    # ---- validation: make sure this really is the requested lot ----
    if not d.get("isLotPage"):
        raise LotError("page loaded but it is not a lot page")
    page_sku = (d.get("pageSku") or "").strip()
    if page_sku and page_sku.upper() != lot["sku"].upper():
        raise LotError(f"lot number mismatch: expected {lot['sku']}, page shows {page_sku}")
    if not page_sku and f"/whisky-lot/{lot['sku'].lower()}/" not in page.url.lower() + "/":
        raise LotError("could not confirm the lot number on the page")
    if need_login and not d.get("loggedIn"):
        raise SessionProblem("The site session is no longer logged in. Run again to log in "
                             "(progress has been saved).")

    title = clean(d.get("title")) or lot.get("title")
    if not title:
        raise LotError("no title found on lot page")

    abv = clean(d.get("abv")) or lot.get("abv_preview")
    size = clean(d.get("size")) or lot.get("size_preview")
    if abv and not ABV_RE.match(abv):
        log.warning("  lot %s: unusual ABV value %r", lot["sku"], abv)
    if size and not SIZE_RE.match(size):
        log.warning("  lot %s: unusual size value %r", lot["sku"], size)

    current_bid = parse_amount(d.get("bid_text")) or lot.get("current_bid")
    thumb = lot.get("first_img_url") or (urljoin(BASE_URL, d["img"]) if d.get("img") else None)

    row = {
        "sku": lot["sku"],
        "title": title,
        "link": lot["link"],
        "current_bid": current_bid,
        "first_img_url": thumb,
        "abv": abv,
        "size": size,
        "close_date": clean(d.get("closeDate")),
        "description": clean(d.get("description")),
        "age": clean(d.get("age")),
        "vintage": clean(d.get("vintage")),
        "cask_type": clean(d.get("cask_type")),
        "region": clean(d.get("region")),
    }
    missing = [k for k in ("current_bid", "abv", "size", "close_date", "description") if not row[k]]
    if missing:
        log.info("  lot %s: not shown on page: %s", lot["sku"], ", ".join(missing))
    return row


# --------------------------------------------------------------------------- #
# Run modes
# --------------------------------------------------------------------------- #
class Runner:
    def __init__(self, cfg: Dict, args, results: ResultsCsv, failed: FailedLots, progress: Progress):
        self.cfg, self.args = cfg, args
        self.results, self.failed, self.progress = results, failed, progress
        self.pacer = Pacer(cfg)
        self.need_login = not args.no_login
        self.saved = 0
        self.failed_now = 0
        self.attempted = 0
        self.consecutive_failures = 0
        self.html_dir = os.path.join(cfg["output_dir"], "html") if args.save_html else None

    def limit_reached(self) -> bool:
        return bool(self.args.max_lots) and self.attempted >= self.args.max_lots

    async def process_lot(self, page, lot: Dict, auction_url: str = "", listing_page: Optional[int] = None,
                          referer: Optional[str] = None) -> None:
        self.attempted += 1
        log.info("Lot %s  %s", lot["sku"], (lot.get("title") or "")[:70])
        try:
            row = await extract_lot_details(page, lot, self.cfg, self.pacer, self.need_login,
                                            self.html_dir, referer)
        except (AccessBlocked, RateLimited) as e:
            self.failed.record(lot, str(e), e.status, auction_url, listing_page)
            self.failed_now += 1
            raise
        except SessionProblem as e:
            self.failed.record(lot, str(e), None, auction_url, listing_page)
            self.failed_now += 1
            raise
        except LotError as e:
            self.failed.record(lot, str(e), e.status, auction_url, listing_page)
            self.failed_now += 1
            self.consecutive_failures += 1
            log.warning("  FAILED lot %s: %s (saved to failed list)", lot["sku"], e)
            if self.consecutive_failures >= self.cfg["max_consecutive_failures"]:
                raise StopRun(f"{self.consecutive_failures} lots failed in a row - stopping to avoid "
                              "hammering the site. Check the log, then run again.")
            return
        self.results.add(row)
        self.failed.remove(lot["sku"])
        self.saved += 1
        self.consecutive_failures = 0
        log.info("  saved: bid=%s abv=%s size=%s closes=%s region=%s",
                 row["current_bid"], row["abv"], row["size"], row["close_date"], row["region"])

    async def scrape_auction(self, page, auction_url: str) -> None:
        key = auction_key(auction_url)
        if self.args.restart:
            self.progress.reset(key)
        state = self.progress.get(key)
        page_no = self.args.start_page if self.args.start_page is not None else state["next_page"]
        if state.get("complete") and self.args.start_page is None and not self.args.restart:
            log.info("All listing pages of %s were already processed. Use --restart to scan the "
                     "listing again (lots already saved are still skipped) or --retry-failed.", key)
            return
        log.info("Auction: %s  (starting at listing page %d)", auction_url, page_no + 1)

        pages_done = 0
        while True:
            if self.args.max_pages and pages_done >= self.args.max_pages:
                log.info("--max-pages %d reached.", self.args.max_pages)
                return
            listing_url = auction_url if page_no == 0 else f"{auction_url}?page={page_no}"
            log.info("--- Listing page %d: %s", page_no + 1, listing_url)
            await self.pacer.wait()
            try:
                await navigate(page, listing_url, self.cfg, expect="div.lot-teaser, .view-empty, .pager")
            except LotError as e:
                raise StopRun(f"Could not load listing page {page_no + 1}: {e}")

            try:
                lots = await extract_lots_from_page(page)
            except PlaywrightError as e:
                if is_browser_closed_error(e):
                    raise
                raise StopRun(f"Listing page {page_no + 1} changed while reading it ({e}). Run again to resume.")
            has_next = await has_selector(page, 'a[rel="next"]')
            if not lots:
                if page_no == 0:
                    raise StopRun(f"No lots found at {listing_url}. Check the month/year or auction URL.")
                log.info("No lots on this page - end of auction.")
                self.progress.update(key, page_no, True)
                return
            if self.need_login and await is_logged_in(page) is False:
                raise SessionProblem("The site session is no longer logged in. Run again to log in.")

            todo = [lot for lot in lots if lot["sku"] not in self.results]
            log.info("Found %d lots (%d already saved, %d to process)", len(lots), len(lots) - len(todo), len(todo))
            for lot in todo:
                if self.limit_reached():
                    log.info("--max-lots %d reached.", self.args.max_lots)
                    return
                await self.process_lot(page, lot, auction_url, page_no, referer=listing_url)

            pages_done += 1
            page_no += 1
            self.progress.update(key, page_no, not has_next)
            if not has_next:
                log.info("Last listing page reached - auction complete.")
                return

    async def retry_failed(self, page) -> None:
        # The lot URL is the source of truth for the lot number (fixes entries written
        # by older versions that dropped suffixes such as "B").
        for old_sku, r in list(self.failed.rows.items()):
            m = re.search(r"/whisky-lot/(\d+[A-Za-z0-9]*)/", r.get("link") or "")
            sku = m.group(1).upper() if m else old_sku
            if sku in self.results:
                self.failed.remove(old_sku)
            elif sku != old_sku:
                self.failed.rows.pop(old_sku)
                self.failed.rows[sku] = dict(r, sku=sku)
                self.failed._save()
        todo = [dict(r) for r in self.failed.rows.values() if r["sku"] not in self.results]
        log.info("Retrying %d failed lots from %s", len(todo), self.failed.path)
        for r in todo:
            if self.limit_reached():
                log.info("--max-lots %d reached.", self.args.max_lots)
                return
            if not r.get("link"):
                log.warning("Lot %s has no URL - skipping", r["sku"])
                continue
            lot = {k: (r.get(k) or None) for k in
                   ("sku", "link", "title", "current_bid", "first_img_url", "abv_preview", "size_preview")}
            page_val = r.get("listing_page")
            await self.process_lot(page, lot, r.get("auction_url", ""),
                                   int(page_val) if page_val and page_val.isdigit() else None)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def load_config() -> Dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.isfile(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            user = json.load(f)
        unknown = [k for k in user if k not in DEFAULT_CONFIG and not k.startswith("_")]
        if unknown:
            print(f"[WARN] Unknown settings in config.json ignored: {unknown}")
        cfg.update({k: v for k, v in user.items() if k in DEFAULT_CONFIG})
    return cfg


def setup_logging(cfg: Dict) -> str:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    os.makedirs(cfg["log_dir"], exist_ok=True)
    log_path = os.path.join(cfg["log_dir"], f"scrape_{datetime.now():%Y%m%d_%H%M%S}.log")
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    log.setLevel(logging.INFO)
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)
    return log_path


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Sequential, resumable Whisky Auctioneer lot scraper.")
    ap.add_argument("--month", help="auction month, e.g. november")
    ap.add_argument("--year", help="auction year, e.g. 2026")
    ap.add_argument("--auction-url", help="auction lots URL instead of --month/--year "
                                          "(e.g. for special auctions)")
    ap.add_argument("--retry-failed", action="store_true", help="only retry lots in failed_lots.csv")
    ap.add_argument("--start-page", type=int, help="listing page to start from (1 = first page)")
    ap.add_argument("--restart", action="store_true",
                    help="scan the auction listing from page 1 again (saved lots are still skipped)")
    ap.add_argument("--max-pages", type=int, default=0, help="stop after N listing pages (testing)")
    ap.add_argument("--max-lots", type=int, default=0, help="stop after N lots (testing)")
    ap.add_argument("--min-delay", type=float, help="override min delay between requests (s)")
    ap.add_argument("--max-delay", type=float, help="override max delay between requests (s)")
    ap.add_argument("--no-login", action="store_true",
                    help="do not require login (CURRENT BID will be empty)")
    ap.add_argument("--save-html", action="store_true",
                    help="save each lot page's HTML in output/html/ for checking/debugging")
    ap.add_argument("--use-proxy", action="store_true", help="use the single proxy in proxies.txt")
    ap.add_argument("--dedupe-csv", action="store_true",
                    help="remove duplicate lot rows from the CSV (a backup is made) and exit")
    # Accepted only so old launch commands do not crash. Login is done in the browser window.
    ap.add_argument("--email", help=argparse.SUPPRESS)
    ap.add_argument("--password", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.start_page is not None:
        if args.start_page < 1:
            ap.error("--start-page must be 1 or higher")
        args.start_page -= 1
    if not (args.retry_failed or args.dedupe_csv or args.auction_url or (args.month and args.year)):
        ap.error("give --month and --year, or --auction-url, or --retry-failed")
    return args


async def main_async(args, cfg: Dict) -> int:
    os.makedirs(cfg["output_dir"], exist_ok=True)
    csv_path = os.path.join(cfg["output_dir"], cfg["csv_file"])
    results = ResultsCsv(csv_path)
    failed = FailedLots(os.path.join(cfg["output_dir"], cfg["failed_file"]), results.skus)
    progress = Progress(os.path.join(cfg["output_dir"], cfg["progress_file"]))
    runner = Runner(cfg, args, results, failed, progress)
    if len(failed):
        log.info("%d lots are waiting in the failed list (use --retry-failed).", len(failed))

    exit_code = 0
    async with async_playwright() as p:
        log.info("Launching browser (profile: %s)...", cfg["profile_dir"])
        context = await launch_browser(p, cfg, args.use_proxy)
        page = context.pages[0] if context.pages else await context.new_page()
        try:
            await ensure_login(context, page, cfg, runner.pacer, args.no_login)
            if args.retry_failed:
                await runner.retry_failed(page)
            else:
                url = normalise_auction_url(args.auction_url) if args.auction_url \
                    else build_lots_url(args.month, args.year)
                await runner.scrape_auction(page, url)
        except StopRun as e:
            exit_code = e.exit_code
            log.error("STOPPED: %s", e)
            if isinstance(e, (AccessBlocked, RateLimited)):
                log.error("The site is refusing access right now. Nothing more will be requested. "
                          "Wait (ideally an hour or more), then run the same command again - it "
                          "resumes automatically and the failed lot is retried.")
        except PlaywrightError as e:
            exit_code = 1
            if is_browser_closed_error(e):
                log.error("STOPPED: the browser window was closed. Everything saved so far is kept; "
                          "run the same command again to resume.")
            else:
                log.exception("STOPPED: unexpected browser error. Everything saved so far is kept; "
                              "run again to resume.")
        except PermissionError as e:
            exit_code = 1
            log.error("STOPPED: could not write %s - is it open in Excel? Close it and run again "
                      "(nothing is lost).", getattr(e, "filename", "") or e)
        finally:
            try:
                await context.close()
            except PlaywrightError:
                pass

    log.info("Run summary: %d lots saved, %d failed this run. CSV total: %d lots. Failed list: %d lots.",
             runner.saved, runner.failed_now, len(results.skus), len(failed))
    log.info("Data: %s | Failed: %s", csv_path, failed.path)
    return exit_code


def main() -> int:
    args = parse_args()
    cfg = load_config()
    if args.min_delay is not None:
        cfg["min_delay"] = args.min_delay
    if args.max_delay is not None:
        cfg["max_delay"] = args.max_delay
    if cfg["max_delay"] < cfg["min_delay"]:
        cfg["max_delay"] = cfg["min_delay"]
    os.chdir(SCRIPT_DIR)  # relative paths (output/, logs/, profile) live next to the script
    log_path = setup_logging(cfg)
    log.info("Log file: %s", log_path)
    if args.email or args.password:
        log.warning("--email/--password are ignored: log in in the browser window instead "
                    "(passwords on the command line are visible to other programs).")
    if args.dedupe_csv:
        ResultsCsv.dedupe(os.path.join(cfg["output_dir"], cfg["csv_file"]))
        return 0
    try:
        return asyncio.run(main_async(args, cfg))
    except KeyboardInterrupt:
        log.warning("Interrupted by user. Everything saved so far is kept; run the same command to resume.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
