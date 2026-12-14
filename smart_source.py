"""Smart list extraction for any website.

Does automatically what you would do by hand in the browser's developer tools:

1. Open the page in a hidden Chromium and record every JSON response.
2. Find the response that holds a list of similar records (the data API).
3. Scroll and click "load more" / "next" so the site requests more pages.
4. Work out how the API pages (page=, offset=, cursor...) and fetch the rest
   directly, in parallel.

If the site has no data API (plain HTML results pages), it falls back to the
repeated elements on the page and follows "next page" links.
"""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
import requests.adapters

from sitescraper_core import USER_AGENT, RobotsCache

# A normal browser string so pages render as usual, plus SiteScraper's own name and
# project link so site owners can see who is visiting and robots.txt rules apply.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36 " + USER_AGENT)
PAGE_KEYS = ("page", "pageindex", "pagenumber", "pageno", "p", "pg", "currentpage")
OFFSET_KEYS = ("offset", "start", "skip", "from", "startindex", "first")
SIZE_KEYS = ("pagesize", "size", "limit", "per_page", "perpage", "rows", "count", "take", "pagelength")
TOTAL_PAGE_KEYS = ("pagecount", "totalpages", "total_pages", "pages", "lastpage", "last_page", "numpages")
TOTAL_ROW_KEYS = ("datacount", "totalcount", "total", "totalitems", "total_count", "totalrecords",
                  "recordstotal", "totalresults", "count", "hits", "nbhits")
MORE_TEXT = re.compile(r"^\s*(load|show|view|see)\s+more|daha\s+fazla|devam|more results|"
                       r"^\s*(next|sonraki|ileri)\b|^[›»>]$", re.I)


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------

def _record_lists(node, path=()):
    """Yield (path, list) for every list of dicts inside a JSON value."""
    if isinstance(node, list):
        dicts = [x for x in node if isinstance(x, dict)]
        if len(dicts) >= 2 and len(dicts) >= len(node) * 0.8:
            yield path, dicts
        for i, x in enumerate(node[:3]):
            yield from _record_lists(x, path + (i,))
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _record_lists(v, path + (k,))


def _score(dicts):
    keys = [set(d) for d in dicts[:50]]
    common = set.intersection(*keys) if keys else set()
    if len(common) < 2:
        return 0
    scalar = sum(1 for k in common if not isinstance(dicts[0].get(k), (dict, list)))
    return len(dicts) * (len(common) + scalar)


def _at(node, path):
    for step in path:
        node = node[step]
    return node


def flatten(record, prefix="", depth=0):
    out = {}
    for key, value in record.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict) and depth < 2:
            out.update(flatten(value, name + ".", depth + 1))
        elif isinstance(value, list):
            if all(not isinstance(x, (dict, list)) for x in value):
                out[name] = "; ".join(str(x) for x in value)
            else:
                out[name] = json.dumps(value, ensure_ascii=False)[:500]
        else:
            out[name] = "" if value is None else value
    return out


def _find_number(node, names, depth=0):
    if isinstance(node, dict) and depth < 3:
        for k, v in node.items():
            if k.lower() in names and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                return int(v)
        for v in node.values():
            if isinstance(v, dict):
                found = _find_number(v, names, depth + 1)
                if found:
                    return found
    return None


def _columns(rows, limit=40):
    seen, order = {}, []
    for row in rows[:200]:
        for k, v in row.items():
            if k not in seen:
                seen[k] = 0
                order.append(k)
            if v not in ("", None):
                seen[k] += 1
    # drop columns that are always empty, keep the page's own order
    cols = [k for k in order if seen[k]]
    return cols[:limit]


# ---------------------------------------------------------------------------
# Request templates and pagination
# ---------------------------------------------------------------------------

class Capture:
    def __init__(self, url, method, post, headers, data):
        self.url, self.method, self.post, self.headers, self.data = url, method, post, headers, data
        parts = urlsplit(url)
        self.endpoint = f"{parts.scheme}://{parts.netloc}{parts.path}"
        self.query = dict(parse_qsl(parts.query, keep_blank_values=True))
        try:
            self.body = json.loads(post) if post else None
        except ValueError:
            self.body = None
            self.form = dict(parse_qsl(post or "", keep_blank_values=True))
        else:
            self.form = None

    def params(self):
        """Flat view {('q'|'b'|'f', key): value} of everything that could page."""
        out = {("q", k): v for k, v in self.query.items()}
        if isinstance(self.body, dict):
            for k, v in self.body.items():
                if not isinstance(v, (dict, list)):
                    out[("b", k)] = v
        if self.form:
            out.update({("f", k): v for k, v in self.form.items()})
        return out


def _num(v):
    try:
        return int(str(v))
    except (TypeError, ValueError):
        return None


class Pager:
    """Knows how to ask the API for page n."""

    def __init__(self, template: Capture, key, kind, first, step):
        self.t, self.key, self.kind, self.first, self.step = template, key, kind, first, step

    def request(self, n):
        where, name = self.key
        value = self.first + n * self.step
        query, body, form = dict(self.t.query), deepcopy(self.t.body), dict(self.t.form or {})
        if where == "q":
            query[name] = str(value)
        elif where == "b":
            body[name] = value if isinstance(self.t.body.get(name), int) else str(value)
        else:
            form[name] = str(value)
        parts = urlsplit(self.t.url)
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
        if self.t.method == "GET":
            return "GET", url, None
        if self.t.body is not None:
            return "POST", url, json.dumps(body)
        return "POST", url, urlencode(form)


def detect_pager(captures: list[Capture], rows_per_page: int):
    """Compare the captured calls to the data endpoint and find the paging parameter."""
    base = captures[0]
    params = base.params()
    if len(captures) >= 2:
        a, b = captures[0].params(), captures[1].params()
        for key in a:
            x, y = _num(a.get(key)), _num(b.get(key))
            if x is not None and y is not None and y > x:
                kind = "offset" if (y - x) > 1 else "page"
                return Pager(base, key, kind, x, y - x)
    # Only one call seen: guess from parameter names.
    for key, value in params.items():
        n = _num(value)
        if n is not None and key[1].lower() in PAGE_KEYS:
            return Pager(base, key, "page", n, 1)
    for key, value in params.items():
        n = _num(value)
        if n is not None and key[1].lower() in OFFSET_KEYS:
            size = next((_num(v) for k, v in params.items() if k[1].lower() in SIZE_KEYS and _num(v)), None)
            return Pager(base, key, "offset", n, size or rows_per_page)
    return None


def bump_page_size(template: Capture, wanted=100):
    """Ask for bigger pages when the API lets the caller choose (fewer requests)."""
    for where_map, where in ((template.query, "q"), (template.body if isinstance(template.body, dict) else {}, "b")):
        for k, v in list(where_map.items()):
            n = _num(v)
            if k.lower() in SIZE_KEYS and n and n < wanted:
                where_map[k] = wanted if isinstance(v, int) else str(wanted)
                return n
    return None


# ---------------------------------------------------------------------------
# HTML fallback, runs inside the page
# ---------------------------------------------------------------------------

DOM_EXTRACT_JS = r"""
() => {
  const clean = s => (s || "").replace(/\s+/g, " ").trim();
  // 1. A real table with a header wins.
  let best = null;
  for (const t of document.querySelectorAll("table")) {
    const rows = [...t.querySelectorAll("tbody tr")].filter(r => r.cells.length > 1);
    if (rows.length < 3) continue;
    let head = [...t.querySelectorAll("thead th, thead td")].map(c => clean(c.innerText));
    if (!head.length) head = [...rows[0].cells].map((_, i) => "Column " + (i + 1));
    const data = rows.map(r => {
      const o = {};
      [...r.cells].forEach((c, i) => {
        o[head[i] || ("Column " + (i + 1))] = clean(c.innerText);
        const a = c.querySelector("a[href]");
        if (a && !o["Link"]) o["Link"] = a.href;
      });
      return o;
    });
    if (!best || data.length > best.length) best = data;
  }
  if (best) return best;
  // 2. Otherwise the biggest group of siblings that look alike (result cards).
  const sig = el => el.tagName + "." + [...el.classList].sort().join(".");
  let group = [], score = 0;
  for (const parent of document.querySelectorAll("body *")) {
    const kids = [...parent.children];
    if (kids.length < 4) continue;
    const counts = {};
    kids.forEach(k => { const s = sig(k); counts[s] = (counts[s] || 0) + 1; });
    for (const [s, n] of Object.entries(counts)) {
      if (n < 4) continue;
      const items = kids.filter(k => sig(k) === s);
      const text = items.reduce((t, k) => t + clean(k.innerText).length, 0) / n;
      if (text < 15 || /^(LI|A|OPTION|SPAN)\.$/.test(s) && text < 40) continue;
      const fields = items[0].querySelectorAll("*").length;
      const sc = n * Math.min(text, 400) * Math.min(fields, 30);
      if (sc > score) { score = sc; group = items; }
    }
  }
  return group.map(el => {
    const o = {};
    const h = el.querySelector("h1,h2,h3,h4,h5,[class*=title],[class*=name]");
    if (h) o["Title"] = clean(h.innerText);
    const leaves = [...el.querySelectorAll("*")].filter(n => !n.children.length && clean(n.innerText));
    let i = 1;
    for (const n of leaves) {
      const t = clean(n.innerText);
      if (t === o["Title"] || t.length > 300) continue;
      const label = (n.getAttribute("itemprop") || [...n.classList][0] || "").replace(/[-_]+/g, " ");
      let key = label && !/^(css|sc|jsx|tw)\b/i.test(label) && label.length < 30 ? label : "Field " + i++;
      while (key in o) key += " ";
      o[key] = t;
    }
    const a = el.matches("a[href]") ? el : el.querySelector("a[href]");
    if (a) o["Link"] = a.href;
    const mail = el.querySelector("a[href^='mailto:']"), tel = el.querySelector("a[href^='tel:']");
    if (mail) o["Email"] = mail.href.slice(7);
    if (tel) o["Phone"] = tel.href.slice(4);
    return o;
  });
}
"""

NEXT_LINK_JS = r"""
(re) => {
  const l = document.querySelector("link[rel=next], a[rel=next]");
  if (l && l.href) return l.href;
  const rx = new RegExp(re, "i");
  const a = [...document.querySelectorAll("a[href]")].find(e => {
    const t = (e.innerText || e.getAttribute("aria-label") || "").trim();
    return t.length < 30 && rx.test(t) && !/more/i.test(t) && !e.getAttribute("href").startsWith("#");
  });
  return a ? a.href : null;
}
"""

CLICK_MORE_JS = r"""
(re) => {
  const rx = new RegExp(re, "i");
  const els = [...document.querySelectorAll("button, a, [role=button], input[type=button], input[type=submit]")];
  const el = els.find(e => {
    const t = (e.innerText || e.value || e.getAttribute("aria-label") || "").trim();
    const r = e.getBoundingClientRect();
    return t.length < 40 && rx.test(t) && r.width > 0 && r.height > 0 && !e.disabled;
  });
  if (!el) return null;
  const label = (el.innerText || el.value || "").trim();
  const isLink = el.tagName === "A" && el.href && !el.href.startsWith("javascript") && !el.getAttribute("href").startsWith("#");
  if (isLink) return {nav: el.href, label};
  el.click();
  return {nav: null, label};
}
"""


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------

class SmartSource:
    def __init__(self, url, stop_event=None, max_rows=20000, max_pages=500, workers=3, timeout=30,
                 respect_robots=True, delay=0.35):
        self.url = url
        self.stop_event = stop_event or threading.Event()
        self.max_rows, self.max_pages, self.workers, self.timeout = max_rows, max_pages, workers, timeout
        self.delay = delay
        self.robots = RobotsCache(requests.Session(), timeout, USER_AGENT) if respect_robots else None
        self.columns: list[str] = []
        self.title = ""

    def _allowed(self, url):
        return self.robots is None or self.robots.allowed(url)

    # -- browser phase ------------------------------------------------------
    def _browse(self, on_status):
        from playwright.sync_api import sync_playwright

        captures: list[Capture] = []
        lock = threading.Lock()

        def on_response(resp):
            try:
                req = resp.request
                if req.resource_type not in ("xhr", "fetch") or resp.status >= 400:
                    return
                if "json" not in (resp.headers.get("content-type") or "") and not resp.url.endswith(".json"):
                    return
                data = resp.json()
                headers = {k: v for k, v in req.headers.items() if not k.startswith(":")}
                with lock:
                    captures.append(Capture(resp.url, req.method, req.post_data, headers, data))
            except Exception:
                pass

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(user_agent=UA, locale="en-US", viewport={"width": 1366, "height": 900})
                ctx.route("**/*", lambda r: r.abort() if r.request.resource_type in ("image", "media", "font")
                          else r.continue_())
                page = ctx.new_page()
                page.on("response", on_response)
                on_status("Opening the page in a hidden browser…")
                page.goto(self.url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass
                self.title = page.title()
                dom_pages = [page.evaluate(DOM_EXTRACT_JS)]
                # Make the site load more: scroll, then click "load more"/"next".
                on_status("Looking for more results (scrolling, load more, next page)…")
                seen_api = len(captures)
                for _ in range(4):
                    if self.stop_event.is_set():
                        break
                    page.mouse.wheel(0, 20000)
                    page.wait_for_timeout(900)
                    clicked = page.evaluate(CLICK_MORE_JS, MORE_TEXT.pattern)
                    if clicked and clicked.get("nav"):
                        page.goto(clicked["nav"], wait_until="domcontentloaded", timeout=self.timeout * 1000)
                    if clicked:
                        try:
                            page.wait_for_load_state("networkidle", timeout=6000)
                        except Exception:
                            pass
                        dom_pages.append(page.evaluate(DOM_EXTRACT_JS))
                    if len(captures) > seen_api + 1 or not clicked:
                        break
                cookies = {c["name"]: c["value"] for c in ctx.cookies()}
                final_url = page.url
                html_next = page.evaluate(NEXT_LINK_JS, MORE_TEXT.pattern)
            finally:
                browser.close()
        return captures, dom_pages, cookies, final_url, html_next

    # -- API phase ----------------------------------------------------------
    def _best_api(self, captures):
        best = None
        for c in captures:
            for path, dicts in _record_lists(c.data):
                s = _score(dicts)
                if s and (best is None or s > best[0]):
                    best = (s, c, path)
        return best

    def _session(self, headers, cookies):
        s = requests.Session()
        s.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=self.workers))
        keep = {k: v for k, v in headers.items()
                if k.lower() in ("accept", "content-type", "authorization", "x-requested-with",
                                 "referer", "origin", "accept-language") or k.lower().startswith("x-")}
        s.headers.update({"User-Agent": UA, **keep})
        s.cookies.update(cookies)
        return s

    def _fetch_api(self, capture, path, cookies, on_rows, on_status, all_caps):
        same = [c for c in all_caps if c.endpoint == capture.endpoint and c.method == capture.method]
        rows_per_page = len(_at(capture.data, path))
        first_rows = [flatten(x) for x in _at(capture.data, path)]
        pager = detect_pager(same, rows_per_page)
        self.columns = _columns(first_rows)
        on_rows(first_rows, None)
        rows = list(first_rows)
        if not pager:
            # Several calls but no paging parameter found: keep what the browser saw.
            for c in same[1:]:
                try:
                    extra = [flatten(x) for x in _at(c.data, path)]
                except (KeyError, IndexError, TypeError):
                    continue
                rows += extra
                on_rows(extra, None)
            on_status(f"Finished: {len(rows):,} rows (no further pages detected).")
            return rows
        total_pages = _find_number(capture.data, TOTAL_PAGE_KEYS)
        total_rows = _find_number(capture.data, TOTAL_ROW_KEYS)
        n = 1
        if (total_rows or 0) > rows_per_page or (total_pages or 0) > 1:
            # Ask for 100 rows per request when the API lets the caller pick a size,
            # then restart from the first page with the bigger pages.
            old = bump_page_size(pager.t)
            if old:
                if pager.kind == "offset":
                    pager.step = 100
                rows_per_page, n, rows = 100, 0, []
                total_pages = -(-total_rows // 100) if total_rows else None
                on_rows(None, "reset")
        if not total_pages and total_rows and total_rows > rows_per_page:
            total_pages = -(-total_rows // rows_per_page)
        session = self._session(capture.headers, cookies)

        def get(n):
            method, url, body = pager.request(n)
            for attempt in range(3):
                if self.stop_event.is_set():
                    return []
                try:
                    r = session.request(method, url, data=body, timeout=self.timeout)
                    r.raise_for_status()
                    return [flatten(x) for x in _at(r.json(), path)]
                except (KeyError, IndexError, TypeError):
                    return []
                except Exception:
                    self.stop_event.wait(1.0 * (attempt + 1))
            return None

        limit = min(self.max_pages, total_pages or self.max_pages)
        label = f"of {total_pages}" if total_pages else "(until the list ends)"
        failed = 0
        firsts = {json.dumps(rows[0], sort_keys=True, default=str)} if rows else set()
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            while n < limit and not self.stop_event.is_set() and len(rows) < self.max_rows:
                batch = list(range(n, min(limit, n + self.workers * 2)))
                results = list(pool.map(get, batch))
                if self.delay:
                    self.stop_event.wait(self.delay)
                ended = False
                for result in results:
                    if result is None:
                        failed += 1
                        continue
                    key = json.dumps(result[0], sort_keys=True, default=str) if result else None
                    if not result or key in firsts:  # empty or repeated page = end of list
                        ended = True
                        break
                    firsts.add(key)
                    rows += result
                    on_rows(result, None)
                n = batch[-1] + 1
                on_status(f"Downloading pages · {n} {label} · {len(rows):,} rows")
                if ended or (not total_pages and all(r is not None and len(r) < rows_per_page for r in results[-1:])):
                    break
        self.columns = _columns(rows)
        suffix = f" ({failed} pages failed)" if failed else "."
        on_status("Stopped by user." if self.stop_event.is_set() else f"Finished: {len(rows):,} rows{suffix}")
        return rows[: self.max_rows]

    # -- HTML phase ---------------------------------------------------------
    def _fetch_html(self, dom_pages, final_url, html_next, cookies, on_rows, on_status):
        rows, seen = [], set()

        def add(batch):
            fresh = []
            for r in batch:
                key = json.dumps(r, sort_keys=True, ensure_ascii=False)
                if key not in seen:
                    seen.add(key)
                    fresh.append(r)
            rows.extend(fresh)
            if fresh:
                on_rows(fresh, None)
            return fresh

        for batch in dom_pages:
            add(batch)
        self.columns = _columns(rows)
        # Classic ?page=N results pages: keep following them with the browser.
        next_url = html_next or _guess_next_page(final_url)
        if next_url and rows and not self.stop_event.is_set():
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    page = browser.new_page(user_agent=UA)
                    page.route("**/*", lambda r: r.abort() if r.request.resource_type in ("image", "media", "font")
                               else r.continue_())
                    count = 1
                    while next_url and count < self.max_pages and not self.stop_event.is_set():
                        if not self._allowed(next_url):
                            on_status("robots.txt disallows the next results page; stopping here.")
                            break
                        if self.delay:
                            self.stop_event.wait(self.delay)
                        page.goto(next_url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
                        try:
                            page.wait_for_load_state("networkidle", timeout=5000)
                        except Exception:
                            pass
                        if not add(page.evaluate(DOM_EXTRACT_JS)):
                            break
                        count += 1
                        on_status(f"Reading result page {count} · {len(rows):,} rows")
                        nxt = page.evaluate(NEXT_LINK_JS, MORE_TEXT.pattern)
                        next_url = nxt or _guess_next_page(page.url)
                finally:
                    browser.close()
        self.columns = _columns(rows)
        on_status("Stopped by user." if self.stop_event.is_set() else f"Finished: {len(rows):,} rows from the page.")
        return rows

    def fetch(self, on_rows=None, on_status=None):
        on_rows = on_rows or (lambda rows, total: None)
        on_status = on_status or (lambda m: None)
        if not self._allowed(self.url):
            on_status("robots.txt asks crawlers not to visit this page, so smart detection was skipped.")
            return []
        captures, dom_pages, cookies, final_url, html_next = self._browse(on_status)
        best = self._best_api(captures)
        if best and not self._allowed(best[1].url):
            on_status("robots.txt disallows the page's data service, so only the visible page is used.")
            best = None
        dom_best = max((len(d) for d in dom_pages), default=0)
        if best and len(_at(best[1].data, best[2])) >= 3:
            on_status(f"Found the site's data service: {best[1].endpoint}")
            return self._fetch_api(best[1], best[2], cookies, on_rows, on_status, captures)
        if dom_best >= 3:
            return self._fetch_html(dom_pages, final_url, html_next, cookies, on_rows, on_status)
        return []


def _guess_next_page(url):
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    for i, (k, v) in enumerate(query):
        if k.lower() in PAGE_KEYS and v.isdigit():
            query[i] = (k, str(int(v) + 1))
            return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    return None
