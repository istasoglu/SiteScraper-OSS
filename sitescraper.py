"""SiteScraper desktop app (WebView2 UI on top of sitescraper_core)."""
import ctypes
import json
import os
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import webview

import sitescraper_core as core

RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
UI_FILE = RESOURCE_DIR / "ui" / "sitescraper.html"
DATA_DIR = Path(os.getenv("LOCALAPPDATA", Path.home())) / "SiteScraper"
SETTINGS_FILE = DATA_DIR / "settings.json"


def load_settings():
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


APP_TITLE = "SiteScraper"


class Api:
    def __init__(self):
        self._window = None
        self.settings = load_settings()
        self.records = []
        self.stop_event = None
        self.running = False

    def _emit(self, event, payload=None):
        if self._window:
            self._window.evaluate_js(f"app.emit({json.dumps(event)}, {json.dumps(payload, ensure_ascii=False, default=str)})")

    def get_state(self):
        return {"options": self.settings.get("options", {}), "recent": self.settings.get("recent", [])}

    def start(self, opts):
        if self.running:
            return {"error": "A crawl is already running."}
        try:
            options = core.CrawlOptions(
                start_url=opts["url"], max_pages=int(opts["max_pages"]), max_depth=int(opts["max_depth"]),
                delay=float(opts["delay"]), timeout=float(opts["timeout"]),
                same_domain=bool(opts["same_domain"]), respect_robots=bool(opts["robots"]),
            ).validated()
        except (ValueError, KeyError, TypeError) as exc:
            return {"error": str(exc)}
        self.settings["options"] = {k: v for k, v in opts.items() if k != "url"}
        recent = [options.start_url] + [u for u in self.settings.get("recent", []) if u != options.start_url]
        self.settings["recent"] = recent[:8]
        save_settings(self.settings)
        self.records = []
        self.stop_event = threading.Event()
        self.running = True

        def on_record(rec):
            self.records.append(rec)
            row = {k: rec[k] for k in ("url", "final_url", "depth", "status", "title", "word_count",
                                       "links_found", "emails", "phones", "error", "content_type")}
            row["i"] = len(self.records) - 1
            self._emit("record", row)

        smart = bool(opts.get("smart", True)) and options.max_pages > 1
        status = lambda m: self._emit("status", m)

        def smart_job():
            """Try to find the page's list first; returns True when it did."""
            try:
                import smart_source  # loads Playwright only when it's needed
            except Exception:
                return False
            src = smart_source.SmartSource(options.start_url, self.stop_event,
                                           max_pages=options.max_pages, timeout=options.timeout,
                                           respect_robots=options.respect_robots, delay=options.delay)
            sent = [False]

            def on_rows(batch, total):
                if total == "reset":
                    self.records = []
                    self._emit("reset")
                    return
                if not sent[0]:
                    sent[0] = True
                    self._emit("dataset", {"columns": src.columns, "title": src.title or "list"})
                start = len(self.records)
                self.records.extend(batch)
                self._emit("rows", {"start": start, "rows": batch, "total": None})
            try:
                rows = src.fetch(on_rows=on_rows, on_status=status)
            except Exception as exc:
                status(f"Smart detection failed ({exc.__class__.__name__}), crawling instead…")
                rows = []
            if not rows:
                if sent[0]:
                    self._emit("reset")
                self.records = []
                return False
            self.records = rows
            self._emit("columns", src.columns)
            return True

        def job():
            found = False
            try:
                found = smart and smart_job()
                if not found and not self.stop_event.is_set():
                    if smart:
                        self._emit("dataset_off")
                        status("No list found on the page, crawling the site instead…")
                    crawler = core.SiteCrawler(options, self.stop_event)
                    crawler.crawl(on_record=on_record, on_status=status)
            except Exception as exc:
                status(f"Error: {exc}")
            finally:
                self.running = False
                n = len(self.records)
                if found:
                    self._emit("done", {"stopped": self.stop_event.is_set(), "count": n, "unit": "rows"})
                    notify(self._window, "List extracted", f"{n:,} rows collected.")
                else:
                    self._emit("done", {"stopped": self.stop_event.is_set(), "count": n})
                    notify(self._window, "Crawl finished", f"{n} pages collected.")

        threading.Thread(target=job, daemon=True).start()
        return {"ok": True, "url": options.start_url, "max": options.max_pages, "dataset": smart}

    def open_table(self):
        """Load a CSV or Excel list so its websites can be checked for contacts."""
        if self.running:
            return {"error": "Wait for the current job to finish."}
        folder = self.settings.get("export_dir") or str(Path.home() / "Desktop")
        res = self._window.create_file_dialog(webview.OPEN_DIALOG, directory=folder,
                                              file_types=("Spreadsheets (*.xlsx;*.xls;*.csv)",))
        if not res:
            return None
        path = res if isinstance(res, str) else res[0]
        try:
            self.records = core.load_table(path)
        except Exception as exc:
            return {"error": str(exc)}
        if not self.records:
            return {"error": "That file has no rows."}
        cols = list(self.records[0].keys())
        self._emit("dataset", {"columns": cols, "title": Path(path).stem})
        self._emit("rows", {"start": 0, "rows": self.records, "total": len(self.records)})
        return {"ok": True, "name": Path(path).name, "count": len(self.records),
                "website": core.website_column(self.records)}

    def find_contacts(self):
        if self.running:
            return {"error": "Wait for the current job to finish."}
        if not self.records or "url" in self.records[0] and "status" in self.records[0]:
            return {"error": "Load a list first: scrape one, or open a spreadsheet."}
        if not core.website_column(self.records) and not core._email_column(self.records):
            return {"error": "This list has no website column to check."}
        self.stop_event = threading.Event()
        self.running = True
        cols = list(self.records[0].keys())
        for c in (core.FOUND_EMAIL, core.FOUND_PHONE, core.FOUND_FROM):
            if c not in cols:
                cols.append(c)
        self._emit("columns", cols)

        def job():
            hits = 0
            try:
                finder = core.ContactFinder(self.stop_event,
                                           respect_robots=bool(self.settings.get("options", {}).get("robots", True)))
                hits = finder.run(self.records, on_row=lambda i, r: self._emit("row", {"i": i, "row": r}),
                                  on_status=lambda m: self._emit("status", m))
            except Exception as exc:
                self._emit("status", f"Error: {exc}")
            finally:
                self.running = False
                self._emit("done", {"stopped": self.stop_event.is_set(), "count": hits, "unit": "rows with contacts"})
                notify(self._window, "Contacts found", f"{hits:,} rows got an email or phone.")
        threading.Thread(target=job, daemon=True).start()
        return {"ok": True}

    def stop(self):
        if self.stop_event:
            self.stop_event.set()

    def detail(self, i):
        rec = dict(self.records[i])
        return rec

    def export(self, fmt):
        if not self.records:
            return {"error": "There are no results to export yet."}
        host = core.site_key(self.records[0].get("url", "")) or "sitescraper"
        name = f"{host}_{datetime.now():%Y-%m-%d_%H%M}.{fmt}"
        folder = self.settings.get("export_dir") or str(Path.home() / "Desktop")
        res = self._window.create_file_dialog(webview.SAVE_DIALOG, directory=folder, save_filename=name)
        if not res:
            return None
        path = res if isinstance(res, str) else res[0]
        if not Path(path).suffix:
            path += "." + fmt
        try:
            out = core.export_records(self.records, path)
        except Exception as exc:
            return {"error": str(exc)}
        self.settings["export_dir"] = str(out.parent)
        save_settings(self.settings)
        return {"path": str(out)}

    def open_path(self, path, reveal=False):
        if reveal:
            subprocess.Popen(["explorer", "/select,", path])
        else:
            os.startfile(path)

    def open_url(self, url):
        if urlsplit(url).scheme in ("http", "https"):
            os.startfile(url)


def notify(window, title, text, ok=True):
    """Finish sound plus a Windows notification, so a long job can run in the background."""
    try:
        import winsound
        winsound.PlaySound("SystemAsterisk" if ok else "SystemHand",
                           winsound.SND_ALIAS | winsound.SND_ASYNC)
    except Exception:
        pass
    try:
        import clr  # noqa: F401
        from System import Action
        from System.Drawing import Icon
        from System.Windows.Forms import NotifyIcon, ToolTipIcon

        def show():
            tray = NotifyIcon()
            tray.Icon = Icon(str(RESOURCE_DIR / "ui" / "app.ico"))
            tray.Text = APP_TITLE
            tray.Visible = True
            tray.ShowBalloonTip(6000, title, text, ToolTipIcon.Info if ok else ToolTipIcon.Warning)
            threading.Timer(12, lambda: window.native.Invoke(Action(tray.Dispose))).start()

        window.native.Invoke(Action(show))
    except Exception:
        pass


def set_window_icon(window):
    try:
        import clr  # noqa: F401  (pythonnet, loaded by pywebview)
        from System import Action
        from System.Drawing import Icon
        icon = Icon(str(RESOURCE_DIR / "ui" / "app.ico"))
        window.native.Invoke(Action(lambda: setattr(window.native, "Icon", icon)))
    except Exception:
        pass


def style_titlebar(window):
    set_window_icon(window)
    try:
        hwnd = window.native.Handle.ToInt32()
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(ctypes.c_int(0x00110F0E)), 4)
    except Exception:
        pass


def window_geometry(saved, w, h):
    """Saved size/position if it still fits on the current screens, else a centred default."""
    import ctypes
    u = ctypes.windll.user32
    try:  # metrics come back in physical pixels only when the process is DPI aware
        aware = u.GetAwarenessFromDpiAwarenessContext(u.GetThreadDpiAwarenessContext())
        scale = u.GetDpiForSystem() / 96 if aware else 1
    except Exception:
        scale = 1
    vx, vy = u.GetSystemMetrics(76) / scale, u.GetSystemMetrics(77) / scale
    vw, vh = u.GetSystemMetrics(78) / scale, u.GetSystemMetrics(79) / scale
    sw, sh = u.GetSystemMetrics(0) / scale, u.GetSystemMetrics(1) / scale
    W = int(min(saved.get("w", w), vw)); H = int(min(saved.get("h", h), vh - 40))
    W = int(min(W, sw * .94)) if "w" not in saved else W
    H = int(min(H, sh * .9)) if "h" not in saved else H
    x, y = saved.get("x"), saved.get("y")
    if x is None or y is None or not (vx - W + 80 <= x <= vx + vw - 80 and vy <= y <= vy + vh - 60):
        x = y = None
    return {"width": W, "height": H, "x": x, "y": y, "maximized": bool(saved.get("max"))}


def track_window(window, settings, save):
    """Remember the normal size, position and maximized state, ignoring minimize."""
    geo = settings.setdefault("window", {})
    state = {"max": geo.get("max", False), "min": False}

    def resized(w, h):
        if not state["max"] and not state["min"] and w > 200 and h > 200:
            geo["w"], geo["h"] = w, h

    def moved(x, y):
        if not state["max"] and not state["min"] and x > -10000 and y > -10000:
            geo["x"], geo["y"] = x, y

    def maximized():
        state["max"] = True; geo["max"] = True

    def minimized():
        state["min"] = True

    def restored():
        if state["min"]:
            state["min"] = False
        else:
            state["max"] = False; geo["max"] = False

    window.events.resized += resized
    window.events.moved += moved
    window.events.maximized += maximized
    window.events.minimized += minimized
    window.events.restored += restored
    window.events.closing += lambda: save(settings)


def main():
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ZenLapis.SiteScraper")
    except Exception:
        pass
    api = Api()
    geo = window_geometry(api.settings.get("window", {}), 1280, 820)
    window = webview.create_window("SiteScraper", url=UI_FILE.as_uri(), js_api=api, **geo, min_size=(1000, 660),
                                   background_color="#0E0F11", text_select=False)
    api._window = window
    window.events.shown += lambda: style_titlebar(window)
    track_window(window, api.settings, save_settings)
    window.events.closing += lambda: (api.stop(), save_settings(api.settings))
    webview.start(gui="edgechromium", private_mode=False, storage_path=str(DATA_DIR / "webview"))


if __name__ == "__main__":
    main()
