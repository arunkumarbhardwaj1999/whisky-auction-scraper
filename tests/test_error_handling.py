"""
Offline tests for the scraper's safety logic (no requests to whiskyauctioneer.com).

A local HTTP server returns 403 / 429 / 404 / 500 / a fake security page / a normal
lot page, and we check that navigate() + the storage classes react correctly.

Run:  python tests/test_error_handling.py
"""
import asyncio
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import login_whiskyauctioneer as ws  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402

HITS = {}

LOT_HTML = """<html><head><title>Test lot</title></head>
<body class="page--product user-logged-out"><article class="lot-full">
<div class="product-header">#1234567</div>
<h1 class="page-title">Test Whisky 12 Year Old&#8203; <span class="hidden">1234567</span></h1>
<div class="auction-info"><div><div class="icon-span"><span class="field__label">Closed</span></div><div>30 Nov 2026</div></div></div>
<div class="field-icon" data-bs-content="ABV"><svg></svg> 40%</div>
<div class="field-icon" data-bs-content="Size"><svg></svg> 70cl</div>
<div class="lot-details"><div class="field field--name-body field__item"><p>Nice dram.</p></div></div>
<div class="field field--name-field-age"><div class="field__item">12 year old</div></div>
<div class="field field--name-field-region"><div class="field__item">Islay</div></div>
</article></body></html>"""

CHALLENGE_HTML = """<html><head><title>Establishing a secure connection ...</title></head>
<body><h1>Hold tight</h1><p>We are establishing a secure connection.</p>
<p>Performance &amp; security by bunny.net</p></body></html>"""

# A challenge page that finishes by itself after 2s (like the real one does in a normal browser)
SELF_RESOLVING_HTML = CHALLENGE_HTML.replace(
    "</body>", "<script>setTimeout(()=>location.href='/lot-ok',2000)</script></body>")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def do_GET(self):
        HITS[self.path] = HITS.get(self.path, 0) + 1
        n = HITS[self.path]
        if self.path == "/lot-ok":
            self._send(200, LOT_HTML)
        elif self.path == "/forbidden":
            self._send(403, "<html><body>Forbidden</body></html>")
        elif self.path == "/challenge-stuck":
            self._send(403, CHALLENGE_HTML)
        elif self.path == "/challenge-resolves":
            self._send(403, SELF_RESOLVING_HTML)
        elif self.path == "/challenge-instant":
            # replaces itself immediately (the race that used to be misread as a hard 403)
            self._send(403, CHALLENGE_HTML.replace("</body>", "<script>location.replace('/lot-ok')</script></body>"))
        elif self.path == "/challenge-to-forbidden":
            self._send(403, CHALLENGE_HTML.replace("</body>", "<script>setTimeout(()=>location.href='/forbidden',1000)</script></body>"))
        elif self.path == "/rate-limited":
            self._send(429, "slow down", {"Retry-After": "2"})
        elif self.path == "/rate-limited-then-ok":
            if n == 1:
                self._send(429, "slow down", {"Retry-After": "1"})
            else:
                self._send(200, LOT_HTML)
        elif self.path == "/server-error-then-ok":
            if n == 1:
                self._send(500, "oops")
            else:
                self._send(200, LOT_HTML)
        else:
            self._send(404, "not found")


CFG = dict(ws.DEFAULT_CONFIG, page_timeout=15, content_timeout=3, challenge_wait=6,
           transient_retries=2, retry_backoff=1, max_retry_after=5)

results = []


def check(name, cond, detail=""):
    results.append((name, cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")


async def expect_exc(page, url, exc_type, expect="h1.page-title"):
    try:
        await ws.navigate(page, url, CFG, expect=expect)
        return None
    except exc_type as e:
        return e
    except Exception as e:  # wrong exception type
        return e


async def run_browser_tests(base):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        status = await ws.navigate(page, base + "/lot-ok", CFG, expect="h1.page-title")
        check("normal page loads", status == 200)
        d = await page.evaluate(ws.LOT_JS)
        check("lot page fields", d["pageSku"] == "1234567" and ws.clean(d["title"]) == "Test Whisky 12 Year Old"
              and d["abv"] == "40%" and d["size"] == "70cl" and ws.clean(d["closeDate"]) == "30 Nov 2026"
              and d["age"] == "12 year old" and d["region"] == "Islay", str(d))

        e = await expect_exc(page, base + "/forbidden", ws.AccessBlocked)
        check("HTTP 403 -> AccessBlocked (stop)", isinstance(e, ws.AccessBlocked) and HITS["/forbidden"] == 1,
              f"{type(e).__name__}: {e}; requests={HITS.get('/forbidden')}")

        t = time.monotonic()
        e = await expect_exc(page, base + "/challenge-stuck", ws.AccessBlocked)
        check("stuck security page -> waits, then AccessBlocked, no re-requests",
              isinstance(e, ws.AccessBlocked) and HITS["/challenge-stuck"] == 1 and time.monotonic() - t >= 5,
              f"{type(e).__name__}: {e}; requests={HITS.get('/challenge-stuck')}")

        status = await ws.navigate(page, base + "/challenge-resolves", CFG, expect="h1.page-title")
        check("self-resolving security page -> waits and continues", status == 200 and
              HITS["/challenge-resolves"] == 1 and "lot-ok" in page.url)

        status = await ws.navigate(page, base + "/challenge-instant", CFG, expect="h1.page-title")
        check("security page that replaces itself instantly -> continues (no false stop)",
              status == 200 and "lot-ok" in page.url)

        e = await expect_exc(page, base + "/challenge-to-forbidden", ws.AccessBlocked)
        check("security page finishing into a real 403 -> AccessBlocked (stop)",
              isinstance(e, ws.AccessBlocked) and getattr(e, "status", None) == 403, f"{type(e).__name__}: {e}")

        e = await expect_exc(page, base + "/rate-limited", ws.RateLimited)
        check("persistent HTTP 429 -> waits once, then RateLimited (stop)",
              isinstance(e, ws.RateLimited) and HITS["/rate-limited"] == 2,
              f"{type(e).__name__}: {e}; requests={HITS.get('/rate-limited')}")

        status = await ws.navigate(page, base + "/rate-limited-then-ok", CFG, expect="h1.page-title")
        check("single HTTP 429 honours Retry-After then continues", status == 200)

        status = await ws.navigate(page, base + "/server-error-then-ok", CFG, expect="h1.page-title")
        check("HTTP 500 is retried with backoff", status == 200 and HITS["/server-error-then-ok"] == 2)

        e = await expect_exc(page, base + "/missing", ws.LotError)
        check("HTTP 404 -> LotError (skip lot, continue)", isinstance(e, ws.LotError) and HITS["/missing"] == 1)

        await browser.close()


def run_storage_tests():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "lots.csv")
        r = ws.ResultsCsv(path)
        row = {k: "" for k in ws.FIELDNAMES}
        row.update(sku="111", title="A £ title", link="x")
        r.add(row)
        r.add(dict(row, sku="222"))
        r2 = ws.ResultsCsv(path)  # reload = resume
        check("CSV reload keeps existing SKUs", r2.skus == {"111", "222"})
        # simulate a crash that left a half-written last line, then append
        with open(path, "a", encoding="utf-8", newline="") as f:
            f.write("333,partial")
        r2.add(dict(row, sku="444"))
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
        check("append after truncated line starts a new line", lines[-1].startswith("444,"), str(lines[-2:]))
        # duplicates from an old run + dedupe
        r2.add(dict(row, sku="111"))
        ws.ResultsCsv.dedupe(path)
        import csv as _csv
        with open(path, encoding="utf-8-sig", newline="") as f:
            skus = [x["sku"] for x in _csv.DictReader(f)]
        check("--dedupe-csv removes duplicates", skus.count("111") == 1, str(skus))

        fl = ws.FailedLots(os.path.join(d, "failed.csv"), set())
        fl.record({"sku": "555", "link": "l"}, "HTTP 403", 403)
        fl.record({"sku": "555", "link": "l"}, "HTTP 403", 403)
        fl2 = ws.FailedLots(os.path.join(d, "failed.csv"), set())
        check("failed list persists and counts attempts", fl2.rows["555"]["attempts"] == "2")
        fl3 = ws.FailedLots(os.path.join(d, "failed.csv"), {"555"})
        check("failed entry dropped once the lot is in the CSV", len(fl3) == 0)

        pr = ws.Progress(os.path.join(d, "progress.json"))
        pr.update("whisky-auctions/x/lots", 3, False)
        check("progress persists", ws.Progress(os.path.join(d, "progress.json")).get("whisky-auctions/x/lots")["next_page"] == 3)

    check("parse_amount", ws.parse_amount("£1,200") == "1,200" and ws.parse_amount("Bid €85.50") == "85.50"
          and ws.parse_amount(None) is None)
    check("ABV/size validation accepts sets", bool(ws.ABV_RE.match("55.2-59.8%")) and bool(ws.SIZE_RE.match("3 x 70cl"))
          and bool(ws.ABV_RE.match("46%")) and bool(ws.SIZE_RE.match("75cl")))


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    ws.log.addHandler(__import__("logging").NullHandler())
    run_storage_tests()
    asyncio.run(run_browser_tests(base))
    server.shutdown()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
