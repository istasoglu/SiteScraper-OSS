"""SiteScraper engine: polite same-site crawler with structured extraction."""
from __future__ import annotations

import csv
import json
import re
import threading
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
import requests.adapters

APP_NAME = "SiteScraper"
USER_AGENT = "SiteScraper/3.0 (+https://github.com/istasoglu/SiteScraper-OSS)"


class RobotsCache:
    """Caches robots.txt per site so every request can be checked cheaply."""

    def __init__(self, session, timeout=15.0, agent=None):
        self.session, self.timeout, self.agent = session, timeout, agent or USER_AGENT
        self._parsers: dict = {}
        self._lock = threading.Lock()

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            parser = self._parsers.get(root)
            if parser is None:
                parser = RobotFileParser()
                parser.set_url(root + "/robots.txt")
                try:
                    response = self.session.get(parser.url, timeout=self.timeout,
                                                headers={"User-Agent": self.agent})
                    parser.parse(response.text.splitlines() if response.ok else [])
                except requests.RequestException:
                    parser.parse([])
                self._parsers[root] = parser
        return parser.can_fetch(self.agent, url)
SKIP_EXTENSIONS = {
    ".7z", ".avi", ".bmp", ".css", ".csv", ".doc", ".docx", ".eot", ".exe",
    ".gif", ".gz", ".ico", ".jpeg", ".jpg", ".js", ".json", ".m4a", ".mkv",
    ".mov", ".mp3", ".mp4", ".mpeg", ".pdf", ".png", ".ppt", ".pptx", ".rar",
    ".rss", ".svg", ".tar", ".tif", ".tiff", ".ttf", ".wav", ".webm", ".webp",
    ".woff", ".woff2", ".xls", ".xlsx", ".xml", ".zip",
}
EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s().-]{7,}\d)")


def normalize_url(value: str, base: str | None = None) -> str:
    value = (value or "").strip()
    if not value:
        raise ValueError("Enter a website URL first.")
    if base:
        value = urljoin(base, value)
    elif "://" not in value:
        value = "https://" + value
    parts = urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"Unsupported URL: {value}")
    host = parts.hostname.lower()
    port = parts.port
    if port and not ((parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), host, path, parts.query, ""))


def site_key(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def same_site(candidate: str, start: str) -> bool:
    left, right = site_key(candidate), site_key(start)
    return left == right or left.endswith("." + right) or right.endswith("." + left)


def can_crawl_url(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return Path(path).suffix not in SKIP_EXTENSIONS


class PageExtractor(HTMLParser):
    """Small dependency-free HTML extractor with script/style suppression."""

    def __init__(self, page_url: str):
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.title_parts: list[str] = []
        self.description = ""
        self.headings: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[str] = []
        self.emails: set[str] = set()
        self.phones: set[str] = set()
        self._ignored_depth = 0
        self._in_title = False
        self._heading: str | None = None
        self._heading_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs_map = {name.lower(): value or "" for name, value in attrs}
        if tag in {"script", "style", "noscript", "svg", "template"}:
            self._ignored_depth += 1
            return
        if self._ignored_depth:
            return
        if tag == "title":
            self._in_title = True
        elif tag in {"h1", "h2", "h3"}:
            self._heading = tag
            self._heading_parts = []
        elif tag == "meta":
            key = (attrs_map.get("name") or attrs_map.get("property") or "").lower()
            if key in {"description", "og:description", "twitter:description"} and not self.description:
                self.description = " ".join(attrs_map.get("content", "").split())
        elif tag in {"a", "area"}:
            href = attrs_map.get("href", "").strip()
            if href.lower().startswith("mailto:"):
                self.emails.update(EMAIL_RE.findall(href[7:].split("?", 1)[0]))
            elif href.lower().startswith("tel:"):
                number = href[4:].strip()
                if number:
                    self.phones.add(number)
            elif href:
                try:
                    self.links.append(normalize_url(href, self.page_url))
                except ValueError:
                    pass

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg", "template"}:
            self._ignored_depth = max(0, self._ignored_depth - 1)
            return
        if self._ignored_depth:
            return
        if tag == "title":
            self._in_title = False
        elif self._heading == tag:
            text = " ".join(" ".join(self._heading_parts).split())
            if text:
                self.headings.append(text)
            self._heading = None
            self._heading_parts = []

    def handle_data(self, data: str) -> None:
        if self._ignored_depth:
            return
        text = " ".join(data.split())
        if not text:
            return
        self.text_parts.append(text)
        if self._in_title:
            self.title_parts.append(text)
        if self._heading:
            self._heading_parts.append(text)

    def result(self) -> dict:
        visible_text = " ".join(self.text_parts)
        self.emails.update(EMAIL_RE.findall(visible_text))
        for number in PHONE_RE.findall(visible_text):
            digits = re.sub(r"\D", "", number)
            if 8 <= len(digits) <= 15:
                self.phones.add(" ".join(number.split()))
        title = " ".join(" ".join(self.title_parts).split())
        unique_links = list(dict.fromkeys(self.links))
        return {
            "title": title,
            "description": self.description,
            "h1": next((heading for heading in self.headings if heading), ""),
            "headings": " | ".join(self.headings[:30]),
            "word_count": len(visible_text.split()),
            "links_found": len(unique_links),
            "emails": "; ".join(sorted(self.emails)),
            "phones": "; ".join(sorted(self.phones)),
            "text": visible_text[:20000],
            "links": unique_links,
        }


@dataclass(frozen=True)
class CrawlOptions:
    start_url: str
    max_pages: int = 50
    max_depth: int = 2
    delay: float = 0.35
    timeout: float = 15.0
    same_domain: bool = True
    respect_robots: bool = True
    workers: int = 6

    def validated(self) -> "CrawlOptions":
        return replace(
            self,
            start_url=normalize_url(self.start_url),
            max_pages=max(1, min(int(self.max_pages), 5000)),
            max_depth=max(0, min(int(self.max_depth), 20)),
            delay=max(0.0, min(float(self.delay), 60.0)),
            timeout=max(2.0, min(float(self.timeout), 120.0)),
            workers=max(1, min(int(self.workers), 16)),
        )


class SiteCrawler:
    """Breadth-first crawler that fetches each depth level concurrently.

    Pages are visited level by level, max_pages is never exceeded, and the
    delay is applied between waves so a site sees at most `workers` requests
    at once.
    """

    def __init__(self, options: CrawlOptions, stop_event: threading.Event | None = None):
        self.options = options.validated()
        self.stop_event = stop_event or threading.Event()
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=self.options.workers * 2)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
        self._robots = RobotsCache(self.session, self.options.timeout)

    def _robot_allowed(self, url: str) -> bool:
        return not self.options.respect_robots or self._robots.allowed(url)

    def _fetch(self, url: str, depth: int):
        record = {
            "url": url, "final_url": url, "depth": depth, "status": "", "content_type": "",
            "title": "", "description": "", "h1": "", "headings": "", "word_count": 0,
            "links_found": 0, "emails": "", "phones": "", "text": "", "error": "",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        discovered = []
        try:
            if not self._robot_allowed(url):
                record["error"] = "Blocked by robots.txt"
            else:
                response = self.session.get(url, timeout=self.options.timeout, allow_redirects=True)
                record["status"] = response.status_code
                record["final_url"] = normalize_url(response.url)
                record["content_type"] = response.headers.get("content-type", "").split(";", 1)[0]
                if "html" not in record["content_type"].lower():
                    record["error"] = "Skipped non-HTML response"
                else:
                    response.encoding = response.encoding or response.apparent_encoding or "utf-8"
                    parser = PageExtractor(record["final_url"])
                    parser.feed(response.text)
                    extracted = parser.result()
                    discovered = extracted.pop("links")
                    record.update(extracted)
        except Exception as exc:  # one bad page must never kill the crawl
            record["error"] = str(exc) or exc.__class__.__name__
        return record, discovered

    def crawl(self, on_record=None, on_status=None):
        from concurrent.futures import ThreadPoolExecutor

        on_record = on_record or (lambda record: None)
        on_status = on_status or (lambda message: None)
        opts = self.options
        queued = {opts.start_url}
        level = [opts.start_url]
        records = []
        with ThreadPoolExecutor(max_workers=opts.workers) as pool:
            for depth in range(opts.max_depth + 1):
                next_level = []
                for start in range(0, len(level), opts.workers):
                    if self.stop_event.is_set() or len(records) >= opts.max_pages:
                        break
                    wave = level[start:start + min(opts.workers, opts.max_pages - len(records))]
                    on_status(f"Fetching pages {len(records) + 1}-{len(records) + len(wave)} of up to {opts.max_pages}")
                    for record, discovered in pool.map(lambda u: self._fetch(u, depth), wave):
                        records.append(record)
                        on_record(record)
                        if depth < opts.max_depth:
                            for link in discovered:
                                if link in queued or not can_crawl_url(link):
                                    continue
                                if opts.same_domain and not same_site(link, opts.start_url):
                                    continue
                                queued.add(link)
                                next_level.append(link)
                    if opts.delay and not self.stop_event.is_set():
                        self.stop_event.wait(opts.delay)
                level = next_level
                if not level or self.stop_event.is_set() or len(records) >= opts.max_pages:
                    break
        on_status("Stopped by user." if self.stop_event.is_set() else f"Finished: {len(records)} pages.")
        return records


FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def spreadsheet_safe(value):
    """Scraped text that starts like a formula is prefixed with ' so Excel shows it as text."""
    if isinstance(value, str) and value.startswith(FORMULA_START):
        return "'" + value
    return value


def export_records(records: list[dict], output: str | Path) -> Path:
    if not records:
        raise ValueError("There are no results to export.")
    path = Path(output).expanduser().resolve()
    if not path.suffix:
        path = path.with_suffix(".xlsx")
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{key: value for key, value in record.items() if key != "links"} for record in records]
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".csv"):
        rows = [{key: spreadsheet_safe(value) for key, value in row.items()} for row in rows]
    if suffix == ".xlsx":
        import pandas as pd

        pd.DataFrame(rows).to_excel(path, index=False)
    elif suffix == ".csv":
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    elif suffix == ".jsonl":
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    elif suffix == ".json":
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        raise ValueError("Output must end in .xlsx, .csv, .json, or .jsonl")
    return path



# ---------------------------------------------------------------- contact finder
CONTACT_HINTS = ("iletisim", "iletişim", "contact", "kontakt", "contacto", "about", "hakkimizda", "hakkımızda", "rezervasyon", "reservation")
FREE_MAIL = {"gmail.com", "hotmail.com", "outlook.com", "yahoo.com", "yandex.com", "icloud.com", "live.com", "mail.ru", "hotmail.com.tr"}
JUNK_MAIL = re.compile(r"\.(png|jpe?g|gif|svg|webp|css|js)$|example\.|sentry|wixpress|domain\.com|email\.com|@2x", re.I)
FOUND_EMAIL, FOUND_PHONE, FOUND_FROM = "Found email", "Found phone", "Found on page"


def website_column(records: list[dict]) -> str | None:
    """Pick the column that holds each row's website."""
    if not records:
        return None
    best, score = None, 0
    for key in records[0].keys():
        if key in (FOUND_EMAIL, FOUND_PHONE, FOUND_FROM):
            continue
        vals = [str(r.get(key) or "") for r in records[:400]]
        hits = sum(1 for v in vals if re.match(r"(https?://|www\.)\S+\.\S+", v.strip(), re.I)
                   and not re.search(r"google\.|openstreetmap|maps\.|goo\.gl", v, re.I))
        bonus = 10 if re.search(r"web|site|url", str(key), re.I) else 1
        if hits * bonus > score:
            best, score = key, hits * bonus
    return best if score else None


def _email_column(records):
    for key in (records[0].keys() if records else []):
        if re.search(r"e-?posta|e-?mail|mail", str(key), re.I) and key != FOUND_EMAIL:
            return key
    return None


def _clean_emails(found, site_host=""):
    out = []
    for e in found:
        e = e.strip(".").lower()
        if JUNK_MAIL.search(e) or len(e) > 80:
            continue
        out.append(e)
    host = site_host.removeprefix("www.")
    out.sort(key=lambda e: (not e.endswith(host) if host else False, e))
    return list(dict.fromkeys(out))


class ContactFinder:
    """Visit each row's website (home page plus its contact pages) and pull emails and phones."""

    def __init__(self, stop_event=None, workers: int = 8, timeout: float = 12, max_pages: int = 4,
                 respect_robots: bool = True):
        self.stop_event = stop_event or threading.Event()
        self.workers, self.timeout, self.max_pages = workers, timeout, max_pages
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.robots = RobotsCache(self.session, timeout) if respect_robots else None
        adapter = requests.adapters.HTTPAdapter(pool_connections=workers * 2, pool_maxsize=workers * 2)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

    def _get(self, url):
        if self.robots and not self.robots.allowed(url):
            return None, url
        try:
            r = self.session.get(url, timeout=self.timeout, allow_redirects=True)
            if r.status_code >= 400 or "html" not in r.headers.get("Content-Type", "html"):
                return None, url
            r.encoding = r.encoding or r.apparent_encoding
            return r.text, r.url
        except requests.RequestException:
            return None, url

    def site(self, url: str) -> dict:
        url = url.strip()
        if not re.match(r"https?://", url, re.I):
            url = "http://" + url
        if self.robots and not self.robots.allowed(url):
            return {FOUND_EMAIL: "", FOUND_PHONE: "", FOUND_FROM: "blocked by robots.txt"}
        html, final = self._get(url)
        if html is None:
            return {FOUND_EMAIL: "", FOUND_PHONE: "", FOUND_FROM: "site unreachable"}
        emails, phones, used = set(), [], []

        def take(page_html, page_url):
            ex = PageExtractor(page_url)
            try:
                ex.feed(page_html)
            except Exception:
                return []
            res = ex.result()
            emails.update(x for x in res["emails"].split("; ") if x)
            phones.extend(x for x in res["phones"].split("; ") if x)
            used.append(page_url)
            return res["links"]

        links = take(html, final)
        host = urlsplit(final).netloc.lower()
        extra = [l for l in links if urlsplit(l).netloc.lower() == host
                 and any(h in l.lower() for h in CONTACT_HINTS)]
        for link in list(dict.fromkeys(extra))[: self.max_pages - 1]:
            if self.stop_event.is_set():
                break
            page, final2 = self._get(link)
            if page:
                take(page, final2)
        seen, tel = set(), []
        for p in phones:
            d = re.sub(r"\D", "", p)[-10:]
            if len(d) == 10 and d not in seen:
                seen.add(d); tel.append(p)
        tel = tel[:3]
        return {FOUND_EMAIL: "; ".join(_clean_emails(emails, host)[:3]),
                FOUND_PHONE: "; ".join(tel),
                FOUND_FROM: used[-1] if (emails or tel) else final}

    def run(self, records: list[dict], on_row=None, on_status=None) -> int:
        """Fills the found columns in place; on_row(index, row) after each one. Returns rows with a hit."""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        col, mail_col = website_column(records), _email_column(records)
        jobs = {}
        for i, rec in enumerate(records):
            rec.setdefault(FOUND_EMAIL, ""); rec.setdefault(FOUND_PHONE, ""); rec.setdefault(FOUND_FROM, "")
            url = str(rec.get(col) or "").strip() if col else ""
            if not url and mail_col:  # no website, but a company email points at one
                dom = str(rec.get(mail_col) or "").split("@")[-1].strip().lower()
                if "." in dom and dom not in FREE_MAIL:
                    url = dom
            if url:
                jobs[i] = url.split()[0].split(";")[0]
        total, done, hits = len(jobs), 0, 0
        if on_status:
            on_status(f"Checking {total:,} websites for contact details…" if total else "No website column found in this list.")
        with ThreadPoolExecutor(self.workers) as pool:
            futs = {pool.submit(self.site, u): i for i, u in jobs.items()}
            for f in as_completed(futs):
                i = futs[f]
                if self.stop_event.is_set():
                    pool.shutdown(cancel_futures=True)
                    break
                try:
                    records[i].update(f.result())
                except Exception:
                    records[i][FOUND_FROM] = "error"
                done += 1
                hits += bool(records[i][FOUND_EMAIL] or records[i][FOUND_PHONE])
                if on_row:
                    on_row(i, records[i])
                if on_status and (done % 5 == 0 or done == total):
                    on_status(f"Contacts: {done:,}/{total:,} sites checked, {hits:,} with details")
        return hits


def load_table(path: str | Path) -> list[dict]:
    """Read a CSV or Excel sheet (first sheet) into a list of dicts."""
    import pandas as pd
    path = Path(path)
    df = pd.read_csv(path, dtype=str) if path.suffix.lower() == ".csv" else pd.read_excel(path, dtype=str)
    return df.fillna("").to_dict("records")
