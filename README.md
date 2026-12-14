# SiteScraper

A desktop website crawler for collecting public page data. Give it a starting URL, set limits, watch results stream in, and export to Excel, CSV, JSON or JSON Lines.

> **Use it responsibly.** SiteScraper is a general-purpose tool. You are responsible for what you scrape and how you use it. Read the [disclaimer](DISCLAIMER.md) before you start.

## What it does

- **Crawls a site.** Collects titles, descriptions, headings, text, links, emails, phone numbers, word counts, status codes and errors. Fetches pages concurrently, stays on the starting site and respects `robots.txt` by default.
- **Smart list detection (on by default).** Many sites load their results with JavaScript. SiteScraper opens the page in a hidden browser, finds the data service behind the list, handles "load more" buttons, infinite scroll and numbered result pages, and collects every row. Falls back to a normal crawl when a page has no list. Needs `python -m playwright install chromium` once.
- **Finds contact details for a list.** Open a CSV or Excel sheet that has a website column, and SiteScraper visits each site's home and contact pages to fill in a public email and phone number.
- **Exports safely.** Text that would run as a spreadsheet formula is written as plain text in Excel and CSV exports.

## Polite by default

- `robots.txt` is checked for normal crawls, smart list detection and the contact finder. You can switch this off, but you take responsibility when you do.
- Requests identify themselves as `SiteScraper/3.0 (+https://github.com/istasoglu/SiteScraper-OSS)`, so site owners can see what is visiting them.
- A delay is applied between waves of requests, and the number of parallel requests is capped.
- Hard limits on pages and depth stop runaway crawls.

## Run (Windows)

Requires Windows 10 or 11, Python 3.12+ and the Edge WebView2 runtime (included with Windows 11).

```powershell
py -m pip install -r requirements.txt
py -m playwright install chromium   # only for smart list detection
pyw sitescraper.py
```

The crawler engine (`sitescraper_core.py`) has no Windows dependency and can be used from any Python script:

```python
from sitescraper_core import CrawlOptions, SiteCrawler, export_records

rows = SiteCrawler(CrawlOptions("https://example.com", max_pages=20)).crawl()
export_records(rows, "example.xlsx")
```

## Not supported

- Pages behind a login, paywall or CAPTCHA. SiteScraper does not try to get around access controls, and you shouldn't either.
- Sites that forbid automated access in their terms, even if `robots.txt` allows it.

## Tests

```bash
python -m unittest -v test_sitescraper
```

## License

MIT, see [LICENSE](LICENSE). The license and the [disclaimer](DISCLAIMER.md) both apply.
