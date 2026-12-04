"""
Independent check of the CSV against the source pages.

Run the scraper with --save-html first; it stores every lot page it extracted in
output/html/<LOT>.html. This script re-reads those pages with Python's own HTML
parser (not the scraper's JavaScript) and confirms that every non-empty CSV value
really appears on the corresponding page.

Run:  python tests/verify_against_html.py
"""
import csv
import html
import os
import re
import sys
from html.parser import HTMLParser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSV_PATH = os.path.join(ROOT, "output", "lots_data.csv")
HTML_DIR = os.path.join(ROOT, "output", "html")


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "svg"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "svg") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def norm(s):
    s = re.sub(r"[​‌‍⁠﻿]", "", s or "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip().lower()


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    with open(CSV_PATH, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    checked = ok_rows = 0
    problems = []
    fields = ["title", "abv", "size", "close_date", "description", "age", "vintage", "cask_type", "region"]
    filled = {k: 0 for k in fields + ["current_bid", "first_img_url"]}
    for row in rows:
        path = os.path.join(HTML_DIR, f"{row['sku']}.html")
        if not os.path.isfile(path):
            continue
        checked += 1
        raw = open(path, encoding="utf-8").read()
        p = TextExtractor()
        p.feed(raw)
        text = norm(" ".join(p.parts))
        row_ok = True
        sku_digits = re.match(r"\d+", row["sku"]).group(0)
        if f"/whisky-lot/{row['sku'].lower()}/" not in row["link"].lower() or f"#{row['sku']}".lower() not in text.replace("# ", "#"):
            problems.append(f"{row['sku']}: lot number not confirmed on page/URL")
            row_ok = False
        for k in fields:
            v = row.get(k) or ""
            if not v:
                continue
            filled[k] += 1
            needle = norm(v)[:120]
            if k == "region":
                missing = [part for part in needle.split(", ") if part not in text]
                if missing:
                    problems.append(f"{row['sku']}: region part(s) {missing} not on page")
                    row_ok = False
                continue
            if needle not in text:
                problems.append(f"{row['sku']}: {k}={v[:60]!r} not found on page")
                row_ok = False
        for k in ("current_bid", "first_img_url"):
            if row.get(k):
                filled[k] += 1
        if row.get("first_img_url") and html.escape(row["first_img_url"], quote=True) not in raw \
                and row["first_img_url"] not in raw:
            # the thumbnail comes from the listing page, so it may legitimately differ;
            # but the lot page normally shows the same image
            img_id = sku_digits
            if img_id not in row["first_img_url"]:
                problems.append(f"{row['sku']}: thumbnail URL does not reference the lot number")
                row_ok = False
        ok_rows += row_ok

    dup = len(rows) - len({r["sku"] for r in rows})
    print(f"CSV rows: {len(rows)} | duplicate lot numbers: {dup}")
    print(f"Rows checked against saved page HTML: {checked} | rows fully matching: {ok_rows}")
    print("Non-empty values per field (of checked rows): " +
          ", ".join(f"{k}={v}" for k, v in filled.items()))
    for pr in problems:
        print("  PROBLEM:", pr)
    return 0 if not problems and dup == 0 and checked else 1


if __name__ == "__main__":
    sys.exit(main())
