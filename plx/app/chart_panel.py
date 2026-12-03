"""
An interactive chart panel for a tkinter window.

Plotly figures are web pages, so they need a browser to be drawn and zoomed.
On Windows the panel hosts Microsoft's WebView2 (the Edge engine) inside a
tkinter frame through ``tkwebview2``, which keeps the chart in the same window
as the controls. Where WebView2 is unavailable (another OS, or a runtime that
was never installed) the panel falls back to opening each chart in the default
browser, so the analysis itself keeps working.

The plotly javascript is written once per session next to the chart pages, so
updating a chart only reloads a few kilobytes of html.
"""

import itertools
import os
import shutil
import sys
import tempfile
import webbrowser
from pathlib import Path
from tkinter import ttk

import plotly.offline

from plx.plotting.figures import PLOT_CONFIG

_IMPORT_ERROR = None

try:
    if sys.platform != "win32":
        raise ImportError("WebView2 is only available on Windows")
    from tkwebview2.tkwebview2 import WebView2, have_runtime
except Exception as err:  # pythonnet, pywebview or the tkwebview2 package is missing
    _IMPORT_ERROR = err
    WebView2 = None
    have_runtime = None

# True when a chart can be drawn inside the window itself
try:
    EMBEDDED_PLOTS = bool(WebView2) and bool(have_runtime())
except Exception as err:  # a runtime check that itself needs missing pieces
    _IMPORT_ERROR = err
    EMBEDDED_PLOTS = False


def unavailable_reason() -> str:
    """Short explanation for the status bar when charts cannot be embedded."""
    if EMBEDDED_PLOTS:
        return ""
    if _IMPORT_ERROR is not None:
        return str(_IMPORT_ERROR)
    return "Microsoft Edge WebView2 runtime is not installed"


# plotly sizes the figure to its container, so the page has to have no margin
# and no scroll bar of its own or the title is cut off at the top
_PAGE_STYLE = (
    "html, body { margin: 0; padding: 0; height: 100%; overflow: hidden; background: #fcfcfb; }"
    ".plotly-graph-div { height: 100% !important; width: 100% !important; }"
)


def _message_page(title, message) -> str:
    """A small standalone page shown in place of a chart."""
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
html, body {{ height: 100%; margin: 0; }}
body {{ display: flex; align-items: center; justify-content: center;
        background: #fcfcfb; color: #898781;
        font-family: "Segoe UI", "Microsoft YaHei", Helvetica, Arial, sans-serif; }}
div {{ width: 100%; max-width: 640px; padding: 0 24px;
       text-align: center; box-sizing: border-box; }}
h1 {{ font-size: 20px; font-weight: 600; color: #0b0b0b; margin: 0 0 8px; }}
p {{ margin: 0; font-size: 13px; line-height: 1.5; }}
</style></head>
<body><div><h1>{title}</h1><p>{message}</p></div></body></html>"""


class ChartPanel(ttk.Frame):
    """A frame that shows one plotly figure at a time."""

    # how long the browser may take to come up before the panel gives up on it
    STARTUP_CHECKS = 30
    STARTUP_INTERVAL = 200  # ms

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self._workdir = Path(tempfile.mkdtemp(prefix="plx_charts_"))
        self._counter = itertools.count(1)
        self._last_figure = None
        self._last_html = None
        self._embedded = False
        self._ready = False
        self._pending = None
        self._poll = None
        self._checks = 0

        if EMBEDDED_PLOTS:
            # Every pywebview app on a machine shares one default Edge profile,
            # and a second process using it at the same time makes WebView2
            # refuse to start with ERROR_BUSY. A profile of our own per run
            # avoids that entirely, and is thrown away with the chart pages.
            os.environ.setdefault("WEBVIEW2_USER_DATA_FOLDER", str(self._workdir / "webview2"))
            try:
                self._view = WebView2(self, 100, 100)
                self._view.pack(fill="both", expand=True)
                self._embedded = True
                # the browser initialises asynchronously and can still fail;
                # watch it so a dead panel is never left grey and empty
                self._poll = self.after(self.STARTUP_INTERVAL, self._wait_for_browser)
            except Exception:
                self._embedded = False

        if not self._embedded:
            self._build_placeholder()
            self._ready = True

        self.bind("<Destroy>", self._on_destroy)

    # ----------------------------------------------------------------- startup
    def _wait_for_browser(self):
        self._poll = None
        try:
            core = getattr(self._view.web, "CoreWebView2", None)
        except Exception:
            core = None
        if core is not None:
            self._ready = True
            self._flush_pending()
            return
        self._checks += 1
        if self._checks >= self.STARTUP_CHECKS:
            self._fall_back_to_browser()
            return
        self._poll = self.after(self.STARTUP_INTERVAL, self._wait_for_browser)

    def _fall_back_to_browser(self):
        """The embedded engine never started: use the default browser instead."""
        self._embedded = False
        self._ready = True
        try:
            self._view.destroy()
        except Exception:
            pass
        self._build_placeholder()
        self._flush_pending()

    # ------------------------------------------------------------------ setup
    def _build_placeholder(self):
        if hasattr(self, "_placeholder_button"):
            return
        placeholder = ttk.Frame(self, padding=24)
        placeholder.pack(fill="both", expand=True)
        ttk.Label(
            placeholder,
            text="Interactive charts are not available in this window",
            font=("", 12, "bold"),
        ).pack(pady=(40, 6))
        ttk.Label(
            placeholder,
            text=(
                "Charts open in your default browser instead.\n"
                f"({unavailable_reason()})"
            ),
            justify="center",
            foreground="#898781",
        ).pack(pady=(0, 14))
        self._placeholder_button = ttk.Button(
            placeholder, text="Open the current chart", command=self.open_in_browser, state="disabled"
        )
        self._placeholder_button.pack()
        self._placeholder_label = ttk.Label(placeholder, text="", foreground="#898781")
        self._placeholder_label.pack(pady=(14, 0))

    # ------------------------------------------------------------------ charts
    @property
    def last_figure(self):
        """The figure currently on screen, or None before the first chart."""
        return self._last_figure

    def show(self, figure, name="chart"):
        """Draw a plotly figure. ``name`` only labels the fallback browser tab."""
        self._last_figure = figure
        html_path = self._write_page(figure)
        self._last_html = html_path
        self._draw(lambda: self._draw_page(html_path, name))

    def show_message(self, title, message):
        """Replace the chart with a short note (the state before a file is open)."""
        self._draw(lambda: self._draw_note(title, message))

    def _draw(self, action):
        """Run a drawing step, or hold it back until the browser is up."""
        if not self._ready:
            self._pending = action
            return
        action()

    def _flush_pending(self):
        action, self._pending = self._pending, None
        if action is not None:
            action()

    def _draw_page(self, html_path, name):
        if self._embedded:
            self._view.load_url(html_path.as_uri())
        else:
            self._placeholder_button.configure(state="normal")
            self._placeholder_label.configure(text=f"Chart ready: {name}")
            webbrowser.open(html_path.as_uri())

    def _draw_note(self, title, message):
        if self._embedded:
            self._view.load_html(_message_page(title, message))
        else:
            self._placeholder_label.configure(text="")

    def _write_page(self, figure):
        js_path = self._workdir / "plotly.min.js"
        if not js_path.exists():
            js_path.write_text(plotly.offline.get_plotlyjs(), encoding="utf-8")

        page = self._workdir / f"chart_{next(self._counter)}.html"
        html = figure.to_html(include_plotlyjs=False, full_html=True, config=PLOT_CONFIG)
        # the page loads the shared plotly bundle instead of carrying 4 MB of it,
        # and loses the default body margin so the chart fills the panel exactly
        html = html.replace(
            "</head>", f"<style>{_PAGE_STYLE}</style>"
            '<script src="plotly.min.js"></script></head>', 1
        )
        page.write_text(html, encoding="utf-8")

        # only the two newest pages are kept; the old ones are what the browser
        # has already drawn and nothing links to them any more. Sorting has to be
        # numeric: plain string order puts "chart_10" before "chart_9", which
        # would delete the page written a moment ago and leave the browser with
        # a file that no longer exists
        pages = sorted(
            self._workdir.glob("chart_*.html"),
            key=lambda path: int(path.stem.split("_", 1)[1]),
        )
        for old in pages[:-2]:
            if old == page:  # never delete the chart we are about to draw
                continue
            try:
                old.unlink()
            except OSError:
                pass
        return page

    def open_in_browser(self):
        """Show the current chart in the default browser."""
        if self._last_html is not None:
            webbrowser.open(self._last_html.as_uri())

    # ------------------------------------------------------------------ teardown
    def _on_destroy(self, event):
        # only react to this frame going away, not to a child widget
        if event.widget is not self:
            return
        if self._poll is not None:
            try:
                self.after_cancel(self._poll)
            except Exception:
                pass
            self._poll = None
        shutil.rmtree(self._workdir, ignore_errors=True)
