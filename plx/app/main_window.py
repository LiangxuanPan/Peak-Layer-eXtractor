#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Peak Layer eXtractor desktop window.

Load a chromatogram (an HPLC text export, an mzML file, or an instrument's
raw data), choose the retention-time window, find the peaks and fit them with
exponential-gaussian models. Raw files are converted locally to mzML with the
bundled ProteoWizard build, so no mzML file has to be prepared beforehand.
The chart is a plotly figure drawn in an embedded WebView2 panel, so any part
of the trace can be zoomed into, panned and hovered without re-running the
analysis.
"""

import collections
import csv
import ctypes
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
from contextlib import contextmanager
from dataclasses import replace
from idlelib.tooltip import Hovertip
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import numpy as np
import pandas as pd

from plx.core import batch
from plx.core import compound_names
from plx.core import peak_analysis
from plx.core import quantitation
from plx.core import raw_conversion
from plx.app.table_view import GridTable
from plx.plotting.figures import (
    calibration_figure,
    fit_figure,
    peaks_figure,
    signal_figure,
    trace_figure,
)
from plx.app.chart_panel import EMBEDDED_PLOTS, ChartPanel, unavailable_reason

# txt (HPLC/CAD exports), mzML (LC-MS/MS) chromatograms and native instrument
# files are all accepted; Waters .raw folders are opened through "Open folder…"
FILE_TYPES = [
    ("Chromatogram and raw files",
     "*.txt *.mzML *.mzml *.raw *.wiff *.wiff2 *.d"),
    ("Text files", "*.txt"),
    ("mzML files", "*.mzML *.mzml"),
    ("Raw instrument files", "*.raw *.wiff *.wiff2 *.d"),
    ("All files", "*.*"),
]

# fit settings, in the order they are read back. The fit panel shows them in
# three columns (variation / sigma / gamma), each ordered Min, Max, Start.
FIT_FIELDS = [
    ("variation", "Center variation (min)",
     "How far a fitted peak centre may move from the detected one, in minutes.\n"
     "Estimated from the peak width and the gap to the next peak."),
    ("sigma_min", "Sigma min (× σ)",
     "Narrowest peak width the fit may use, as a multiple of σ."),
    ("sigma_max", "Sigma max (× σ)",
     "Widest peak width the fit may use, as a multiple of σ."),
    ("sigma_center", "Sigma start (× σ)",
     "Starting peak width, as a multiple of σ."),
    ("gamma_min", "Gamma min (× σ)",
     "Smallest skew term the fit may use, as a multiple of σ."),
    ("gamma_max", "Gamma max (× σ)",
     "Largest skew term the fit may use, as a multiple of σ."),
    ("gamma_center", "Gamma start (× σ)",
     "Starting skew term, as a multiple of σ."),
]

# these entries are shown as multiples of the typical peak width (σ) and are
# converted back to minutes before the fit; variation stays in minutes
SIGMA_SCALED_FIELDS = frozenset({
    "sigma_min", "sigma_max", "sigma_center",
    "gamma_min", "gamma_max", "gamma_center",
})

def make_dpi_aware():
    """
    Crisp text on a high-DPI screen, and an STA apartment for WebView2.
    Both have to happen before the window and the browser panel exist.
    """
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        # COINIT_APARTMENTTHREADED - WebView2 refuses to start in an MTA thread
        ctypes.windll.ole32.CoInitializeEx(None, 0x2)
    except Exception:
        pass


def choose_from_list(
    labels, parent, *, title, heading, prompt, preselect=0,
    confirm_label="Load",
):
    """
    Show a searchable list and return the index of the chosen entry, or None
    when the dialog is cancelled. A single entry is returned without a dialog.
    """
    if len(labels) == 1:
        return 0

    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.transient(parent)
    dialog.grab_set()
    dialog.resizable(True, True)

    header = ttk.Frame(dialog, padding=(14, 12, 14, 6))
    header.pack(fill="x")
    ttk.Label(header, text=heading, font=("", 11, "bold")).pack(anchor="w")
    ttk.Label(header, text=prompt, foreground="#898781").pack(anchor="w")

    body = ttk.Frame(dialog, padding=(14, 4, 14, 4))
    body.pack(fill="both", expand=True)

    query = tk.StringVar()
    search = ttk.Entry(body, textvariable=query)
    search.pack(fill="x", pady=(0, 8))

    list_frame = ttk.Frame(body)
    list_frame.pack(fill="both", expand=True)
    listbox = tk.Listbox(
        list_frame,
        height=min(15, max(5, len(labels))),
        width=78,
        activestyle="none",
        exportselection=False,
        borderwidth=1,
        relief="solid",
        highlightthickness=0,
        selectbackground="#2a78d6",
        selectforeground="#ffffff",
    )
    scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=listbox.yview)
    listbox.configure(yscrollcommand=scrollbar.set)
    listbox.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    shown = []

    def refill(*_):
        text = query.get().strip().lower()
        shown.clear()
        listbox.delete(0, "end")
        for index, label in enumerate(labels):
            if text in label.lower():
                shown.append(index)
                listbox.insert("end", label)
        if shown:
            # keep the caller's suggestion selected while it is still visible
            default = shown.index(preselect) if preselect in shown else 0
            listbox.selection_clear(0, "end")
            listbox.selection_set(default)
            listbox.activate(default)
            listbox.see(default)

    query.trace_add("write", refill)
    refill()

    chosen = {"index": None}

    def on_load(event=None):
        selection = listbox.curselection()
        if not selection:
            return
        chosen["index"] = shown[selection[0]]
        dialog.destroy()

    buttons = ttk.Frame(dialog, padding=(14, 6, 14, 12))
    buttons.pack(fill="x")
    ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
    ttk.Button(
        buttons, text=confirm_label, style="Accent.TButton", command=on_load
    ).pack(side="right", padx=(0, 8))

    listbox.bind("<Double-Button-1>", on_load)
    dialog.bind("<Return>", on_load)
    dialog.bind("<Escape>", lambda event: dialog.destroy())
    search.focus_set()

    parent.wait_window(dialog)
    return chosen["index"]


def choose_trace(traces, parent):
    """
    Asks which chromatogram to analyse when an mzML file holds several
    (e.g. the MRM transitions of an SRM method).
    Returns the chosen trace, or None if the user cancels.
    """
    if len(traces) == 1:
        return traces[0]

    labels = [trace[0] for trace in traces]
    preselect = labels.index("TIC") if "TIC" in labels else 0
    index = choose_from_list(
        labels, parent,
        title="Select chromatogram",
        heading=f"This file contains {len(traces)} chromatograms",
        prompt="Pick the trace to analyse. The total ion current is preselected.",
        preselect=preselect,
    )
    return None if index is None else traces[index]


def choose_converted_file(files, parent, typed_name=""):
    """
    Asks which mzML to analyse when one raw acquisition produced several.
    An AB SCIEX .wiff, for example, can hold a whole sequence of samples, so
    msconvert writes one mzML per sample.
    Returns the chosen path, or None if the user cancels.
    """
    if len(files) == 1:
        return files[0]

    lower_typed = typed_name.strip().lower()
    preselect = 0
    if lower_typed:
        for index, path in enumerate(files):
            if path.stem.lower() == lower_typed:
                preselect = index
                break
        else:
            for index, path in enumerate(files):
                if lower_typed in path.stem.lower():
                    preselect = index
                    break

    index = choose_from_list(
        [path.name for path in files], parent,
        title="Select converted sample",
        heading=f"This raw acquisition produced {len(files)} mzML files",
        prompt="Pick the sample to analyse. The mzML files were written locally.",
        preselect=preselect,
    )
    return None if index is None else files[index]


class MainWindow:
    """The whole workflow lives here: load, window, detect, fit, export."""

    # shared by the paned window and the width slider under the chart
    CHART_MIN_WIDTH = 380
    # the peak controls start at their content width; the chart gets the rest
    CONTROLS_MIN_WIDTH = 380
    CONTROLS_DEFAULT_WIDTH = 400
    # the wizard dock is an ordinary draggable pane; 560 px shows the sample
    # table and its hint text without crowding the chart on a 1500 px window
    METHOD_MIN_WIDTH = 360
    METHOD_DEFAULT_WIDTH = 560
    SASH_WIDTH = 6

    def __init__(self, root):
        self.root = root

        # trace as loaded, then the analysed window
        self.sample_name = ""
        self.time = None
        self.raw = None
        self.x = None
        self.y = None
        self.denoised = None
        self.start = None
        self.end = None

        # results of the two analysis steps
        self.peak_times = None
        self.peak_heights = None
        self.areas = []
        self.peak_tops = []  # (retention time, height) at the top of each fitted peak
        # reference σ in minutes for the × σ fit fields, set by Identify peaks
        self._fit_sigma_unit = None

        # raw -> mzML conversion running in a worker thread
        self._conversion_job = None
        # quantitation dock: the method/batch builder is a full-height column
        # on the left, the chart, peak controls and results table share the
        # right side, so reviewing peaks never leaves this window
        self._method_dock = None
        self._method_host = None
        self._method_visible = False
        # last width the user dragged the wizard pane to; reused when the dock
        # is hidden and opened again
        self._method_width = self.METHOD_DEFAULT_WIDTH
        self._quant_mode = False
        self._quant_results = []
        self._quant_fits = {}
        # peaks saved with Use Peak, keyed by (sample path, trace, component);
        # revisiting one of these rows restores the chart instead of fitting it
        # again
        self._quant_peak_snapshots: dict[tuple, dict] = {}
        self._quant_running = False
        self._quant_syncing = False
        self._quant_load_job = None
        self._quant_loaded_key = None
        # the runs of the last method, in result order, so the viewer can step
        # through the fitted chromatograms left and right; each entry is a
        # (BatchTask, BatchSettings) pair because a method run gives every
        # analyte its own window
        self._batch_runs = []
        self._batch_index = -1
        # MultiQuant views under the chart: Results Table, Peak Review,
        # Calibration Curve and Statistics all read the same result rows
        self._quant_view = "results"
        self._review_component = ""
        self._review_indices: list[int] = []
        self._review_syncing = False
        self._calibration_component = ""
        self._show_qcs = tk.IntVar(value=1)
        self._show_legend = tk.IntVar(value=1)
        # area columns read in scientific notation on request; values always
        # stay in base units (no K/M scaling)
        self.sci_area_var = tk.BooleanVar(value=False)
        self._chart_is_calibration = False
        self._chromatogram_figure = None
        # recently read mzML traces, keyed by path (file mtime checked)
        self._mzml_cache = collections.OrderedDict()
        # compound names uploaded by the user for Waters/Thermo transitions
        self._compound_table = None
        self._compound_name_dir = None

        self._configure_window()
        self._configure_style()
        self._build_menu()
        self._build_ui()
        self._bind_shortcuts()
        self._refresh_state()

        if EMBEDDED_PLOTS:
            self.set_status("Ready. Open a chromatogram to begin.")
        else:
            self.set_status(f"Ready. Charts open in your browser: {unavailable_reason()}")

    # ------------------------------------------------------------------ setup
    def _configure_window(self):
        self.root.title("Peak Layer eXtractor")
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)
        self.root.minsize(1000, 740)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        width, height = 1240, 920
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        left = max(0, (screen_w - width) // 2)
        top = max(0, (screen_h - height) // 3)
        self.root.geometry(f"{width}x{height}+{left}+{top}")

        # tk works in points; match them to the real screen resolution
        try:
            self.root.tk.call("tk", "scaling", self.root.winfo_fpixels("1i") / 72.0)
        except tk.TclError:
            pass

    def _configure_style(self):
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")

        base = tkfont.nametofont("TkDefaultFont")
        family = "Segoe UI" if sys.platform == "win32" else base.cget("family")
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=family, size=10)
            except tk.TclError:
                pass

        style.configure(".", font=(family, 10))
        style.configure("TButton", padding=(10, 6))
        style.configure(
            "Accent.TButton", background="#2a78d6", foreground="#ffffff",
            padding=(16, 8), borderwidth=0, focuscolor="#2a78d6",
        )
        style.map(
            "Accent.TButton",
            background=[("disabled", "#d8d7d1"), ("active", "#1c5cab")],
            foreground=[("disabled", "#f2f1ed")],
        )
        style.configure("TEntry", padding=4)
        style.configure("TLabelframe", padding=10, borderwidth=1)
        style.configure("TLabelframe.Label", font=(family, 10, "bold"), foreground="#52514e")
        style.configure("Hint.TLabel", foreground="#898781")
        style.configure("Status.TLabel", background="#f3f2ee", padding=(12, 7), foreground="#52514e")
        # the clam theme draws a ticked box as a cross, which reads as "no";
        # the toggles are classic check buttons, coloured to sit in the panel
        self._toggle_bg = style.lookup("TLabelframe", "background") or "#dcdad5"
        self._toggle_fg = style.lookup("TCheckbutton", "foreground") or "#0b0b0b"
        self._body_font = (family, 10)

        style.configure("Treeview", rowheight=24, fieldbackground="#fcfcfb", background="#fcfcfb")
        style.configure(
            "Treeview.Heading",
            font=(family, 10, "bold"),
            padding=(10, 6),
            relief="flat",
            background="#f3f2ee",
            foreground="#52514e",
        )

    def _toggle(self, parent, text, variable, onvalue=1, offvalue=0):
        """A check box whose ticked state is unambiguous."""
        return tk.Checkbutton(
            parent,
            text=text,
            variable=variable,
            onvalue=onvalue,
            offvalue=offvalue,
            anchor="w",
            font=self._body_font,
            bg=self._toggle_bg,
            fg=self._toggle_fg,
            activebackground=self._toggle_bg,
            activeforeground=self._toggle_fg,
            disabledforeground="#a5a39d",
            selectcolor="#ffffff",
            highlightthickness=0,
            bd=0,
            padx=0,
        )

    def _build_menu(self):
        menubar = tk.Menu(self.root)

        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="New Results Table…", accelerator="Ctrl+N",
                              command=self.new_results_table)
        file_menu.add_separator()
        file_menu.add_command(label="Open data…", accelerator="Ctrl+O",
                              command=self.open_data)
        file_menu.add_command(label="Import Quantitation Method…",
                              command=self.import_method)
        file_menu.add_command(label="Upload compound table…",
                              command=self.upload_compound_table)
        file_menu.add_command(label="Clear compound table",
                              command=self.clear_compound_table)
        file_menu.add_command(label="Export Results Table…", accelerator="Ctrl+E",
                              command=self.export_quant_csv)
        file_menu.add_separator()
        file_menu.add_command(label="Conversion settings…", command=self.conversion_settings)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        edit_menu = tk.Menu(menubar, tearoff=0)
        edit_menu.add_command(label="Modify Results Table Method…",
                              command=self.modify_method)
        edit_menu.add_separator()
        edit_menu.add_command(label="Save Quantitation Method…",
                              command=self.save_method)
        menubar.add_cascade(label="Edit", menu=edit_menu)

        view_menu = tk.Menu(menubar, tearoff=0)
        for label, key in (
            ("Results Table", "results"),
            ("Peak Review", "review"),
            ("Calibration Curve", "calibration"),
            ("Statistics", "statistics"),
        ):
            view_menu.add_command(
                label=label, command=lambda name=key: self.show_quant_view(name)
            )
        view_menu.add_separator()
        view_menu.add_checkbutton(
            label="Area in scientific notation",
            variable=self.sci_area_var,
            command=self._apply_area_notation,
        )
        menubar.add_cascade(label="View", menu=view_menu)

        chart_menu = tk.Menu(menubar, tearoff=0)
        chart_menu.add_command(label="Zoom (drag)", command=lambda: self._set_dragmode("zoom"))
        chart_menu.add_command(label="Pan (drag)", command=lambda: self._set_dragmode("pan"))
        chart_menu.add_command(label="Open chart in browser", command=self.chart_open_browser)
        menubar.add_cascade(label="Chart", menu=chart_menu)

        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="About Peak Layer eXtractor", command=self.show_about)
        menubar.add_cascade(label="Help", menu=help_menu)

        self.root.config(menu=menubar)

    def _build_ui(self):
        self._build_header()
        self._build_workspace()
        self._build_quant_results()
        self._build_status()

    def _build_header(self):
        header = ttk.Frame(self.root, padding=(12, 10, 12, 4))
        header.grid(row=0, column=0, sticky="we")
        header.columnconfigure(2, weight=1)
        self.header = header

        # Open data… and New Results Table… live in the File menu (Ctrl+O /
        # Ctrl+N).  The settings dock has a compact toggle so it can be
        # collapsed without closing the results table.
        self.method_toggle_button = ttk.Button(
            header, text="▶ Settings", width=12,
            command=self.toggle_method_dock, state="disabled",
        )
        self.method_toggle_button.grid(row=0, column=0, sticky="w")
        Hovertip(
            self.method_toggle_button,
            "Show or hide the settings dock on the left.\n"
            "The results table stays where it is.",
        )

        self.trace_var = tk.StringVar(value="No chromatogram loaded")
        ttk.Label(header, textvariable=self.trace_var, style="Hint.TLabel").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(6, 0)
        )

        self.quick_switch_label = ttk.Label(header, text="Quick switch")
        self.quick_switch_label.grid(
            row=2, column=0, padx=(0, 6), pady=(6, 0)
        )
        self.quick_sample_var = tk.StringVar()
        self.quick_sample_combo = ttk.Combobox(
            header, textvariable=self.quick_sample_var, state="disabled", width=28
        )
        self.quick_sample_combo.grid(row=2, column=1, sticky="w", pady=(6, 0))
        self.quick_sample_combo.bind("<<ComboboxSelected>>", self._quick_switch_sample)
        # column 2 absorbs the spare width, so the compound group stays flush
        # with the right edge instead of drifting away from its label
        self.compound_label = ttk.Label(header, text="Compound")
        self.compound_label.grid(
            row=2, column=3, padx=(0, 6), pady=(6, 0)
        )
        self.quick_compound_var = tk.StringVar()
        self.quick_compound_combo = ttk.Combobox(
            header, textvariable=self.quick_compound_var, state="disabled", width=48
        )
        self.quick_compound_combo.grid(
            row=2, column=4, sticky="w", pady=(6, 0)
        )
        self.quick_compound_combo.bind(
            "<<ComboboxSelected>>", self._quick_switch_compound
        )
        # only the single-trace peak view needs these; Results Table hides them
        self._quick_switch_widgets = (
            self.quick_switch_label, self.quick_sample_combo,
            self.compound_label, self.quick_compound_combo,
        )
        self._set_quick_switch_visible(False)
        Hovertip(
            self.quick_sample_combo,
            "Other mzML samples in the same converted dataset.\n"
            "Selecting one keeps the current compound when it exists.",
        )
        Hovertip(
            self.quick_compound_combo,
            "Chromatograms in the current sample.\n"
            "TIC and BPC are listed first.",
        )

        # stepping through a batch: one fitted chromatogram per run, in the
        # order of the results table, reachable with the arrow keys
        self.batch_nav = ttk.Frame(header)
        # in the first row: the chart keeps the height a fourth header row
        # would take from it
        self.batch_nav.grid(row=0, column=3, sticky="e")
        self.batch_prev_button = ttk.Button(
            self.batch_nav, text="‹ Prev", width=8, command=lambda: self._batch_step(-1)
        )
        self.batch_prev_button.pack(side="left")
        self.batch_pos_var = tk.StringVar()
        ttk.Label(
            self.batch_nav, textvariable=self.batch_pos_var
        ).pack(side="left", padx=12)
        self.batch_next_button = ttk.Button(
            self.batch_nav, text="Next ›", width=8, command=lambda: self._batch_step(1)
        )
        self.batch_next_button.pack(side="left")
        Hovertip(
            self.batch_prev_button,
            "Previous quantitation result. Left arrow works too.\n"
            "The results table and method stay open while you review.",
        )
        Hovertip(
            self.batch_next_button,
            "Next quantitation result. Right arrow works too.",
        )
        self.batch_nav.grid_remove()

        self._quick_files: list[Path] = []
        self._quick_path: Path | None = None
        self._quick_traces: list[tuple[str, int]] = []
        self._quick_data: list = []
        # (mzML path, trace index) of the trace in the chart, so the method
        # pane can tell whether an analyte is the one on screen
        self._chart_source: tuple[Path, int] | None = None

    def _build_workspace(self):
        # the chart and the peak controls are two panes with a draggable sash;
        # the method/batch dock is a third pane on the left, added and removed
        # as the quantitation workspace is opened and closed
        # Outer pane: the settings dock on the left, everything else on the
        # right.  Keeping the chart, controls and results together lets the
        # settings dock run the full height of the window even after Finish.
        self.main_pane = tk.PanedWindow(
            self.root,
            orient=tk.HORIZONTAL,
            sashwidth=self.SASH_WIDTH,
            sashrelief=tk.FLAT,
            sashcursor="sb_h_double_arrow",
            borderwidth=0,
            background="#d8d7d1",
            showhandle=False,
        )
        self.main_pane.grid(row=1, column=0, sticky="nsew")
        # remember only a width the user chose, not one forced by shrinking
        # the whole window
        self.main_pane.bind("<ButtonRelease-1>", self._on_sash_release)

        self.right_area = ttk.Frame(self.main_pane)
        self.right_area.columnconfigure(0, weight=1)
        self.right_area.rowconfigure(0, weight=1)
        self.main_pane.add(
            self.right_area, minsize=self.CHART_MIN_WIDTH, stretch="always"
        )

        # Inner pane: the chart beside its peak controls.
        self.workspace = tk.PanedWindow(
            self.right_area,
            orient=tk.HORIZONTAL,
            sashwidth=self.SASH_WIDTH,
            sashrelief=tk.FLAT,
            sashcursor="sb_h_double_arrow",
            borderwidth=0,
            background="#d8d7d1",
            showhandle=False,
        )
        self.workspace.grid(row=0, column=0, sticky="nsew")

        self._build_chart_area(self.workspace)

        self.controls_frame = ttk.Frame(self.workspace)
        self.workspace.add(
            self.controls_frame,
            minsize=self.CONTROLS_MIN_WIDTH,
            width=self.CONTROLS_DEFAULT_WIDTH,
            stretch="never",
        )
        self._build_controls(self.controls_frame)

    def _build_chart_area(self, parent):
        chart_frame = ttk.Frame(parent, padding=(12, 4, 8, 4))
        parent.add(chart_frame, minsize=self.CHART_MIN_WIDTH, stretch="always")
        chart_frame.rowconfigure(0, weight=1)
        chart_frame.columnconfigure(0, weight=1)
        self.chart_frame = chart_frame

        self.chart = ChartPanel(chart_frame)
        self.chart.grid(row=0, column=0, sticky="nsew")
        self.chart.show_message(
            "Open a chromatogram to begin",
            "HPLC text exports, mzML files and raw Thermo, AB SCIEX "
            "or Waters data are all supported. A Waters folder holding one "
            ".raw per sample opens as one multi-sample dataset.",
        )

    def _build_controls(self, parent):
        """The parameter panels, in a scrollable column beside the chart."""
        parent.rowconfigure(0, weight=1)
        parent.columnconfigure(0, weight=1)

        canvas = tk.Canvas(
            parent,
            highlightthickness=0,
            borderwidth=0,
            background=self.root.cget("background"),
        )
        scroll = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        inner = ttk.Frame(canvas, padding=(6, 8, 8, 12))
        # the panels fill the column when the sash widens it; without the
        # weight they stay at their requested width and leave a blank strip
        inner.columnconfigure(0, weight=1)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind(
            "<Configure>",
            lambda event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(window, width=event.width),
        )
        self._build_analysis(inner)
        self._build_results(inner)
        self._bind_wheel(inner, canvas)

    def _bind_wheel(self, widget, canvas):
        """Scroll the controls panel with the wheel anywhere over it."""
        if isinstance(widget, GridTable):
            return  # the results table scrolls its own rows
        widget.bind(
            "<MouseWheel>",
            lambda event: canvas.yview_scroll(int(-event.delta / 120), "units"),
        )
        for child in widget.winfo_children():
            self._bind_wheel(child, canvas)

    def _build_analysis(self, parent):
        analysis = ttk.Frame(parent)
        analysis.grid(row=0, column=0, sticky="we")
        analysis.columnconfigure(0, weight=1)

        # 1 - retention-time window -------------------------------------
        self.window_box = ttk.LabelFrame(analysis, text="1 · Analysis window", padding=(10, 8))
        self.window_box.grid(row=0, column=0, sticky="we")

        window_row = ttk.Frame(self.window_box)
        window_row.grid(row=0, column=0, sticky="we")
        ttk.Label(window_row, text="Start").grid(row=0, column=0, sticky="w")
        self.start_var = tk.StringVar()
        self.start_entry = ttk.Entry(window_row, textvariable=self.start_var, width=7)
        self.start_entry.grid(row=0, column=1, padx=(6, 14))
        ttk.Label(window_row, text="End").grid(row=0, column=2, sticky="w")
        self.end_var = tk.StringVar()
        self.end_entry = ttk.Entry(window_row, textvariable=self.end_var, width=7)
        self.end_entry.grid(row=0, column=3, padx=(6, 10))
        ttk.Label(window_row, text="min", style="Hint.TLabel").grid(row=0, column=4)
        self.update_button = ttk.Button(
            window_row, text="Update", command=self.update_window
        )
        self.update_button.grid(row=0, column=5, padx=(10, 0))

        # denoising settings are optional overrides of the automatic values;
        # they share one row and show their defaults instead of blank fields
        denoise_row = ttk.Frame(self.window_box)
        denoise_row.grid(row=1, column=0, sticky="we", pady=(8, 0))

        smooth_label = ttk.Label(denoise_row, text="Smoothing")
        smooth_label.grid(row=0, column=0, sticky="w")
        Hovertip(
            smooth_label,
            "Moving-average window in samples.\n"
            "auto = derived from the narrowest peak in the window; 1 = off.",
        )
        self.smooth_var = tk.StringVar(value="auto")
        self.smooth_entry = ttk.Entry(denoise_row, textvariable=self.smooth_var, width=7)
        self.smooth_entry.grid(row=0, column=1, padx=(6, 20))

        lambda_label = ttk.Label(denoise_row, text="Baseline λ")
        lambda_label.grid(row=0, column=2, sticky="w")
        Hovertip(
            lambda_label,
            "Stiffness of the psalsa baseline.\n"
            "1e10 is the default; smaller values follow a curved baseline more closely.",
        )
        self.lambda_var = tk.StringVar(value="1e10")
        self.lambda_entry = ttk.Entry(denoise_row, textvariable=self.lambda_var, width=7)
        self.lambda_entry.grid(row=0, column=3, padx=(6, 0))

        for entry in (self.start_entry, self.end_entry, self.smooth_entry, self.lambda_entry):
            entry.bind("<Return>", lambda event: self.update_window())

        # 2 - peak detection -------------------------------------------
        self.peak_box = ttk.LabelFrame(analysis, text="2 · Peak detection", padding=(10, 8))
        self.peak_box.grid(row=1, column=0, sticky="we", pady=(10, 0))

        prom_label = ttk.Label(self.peak_box, text="Prominence (%)")
        prom_label.grid(row=0, column=0, sticky="w")
        Hovertip(
            prom_label,
            "How far a peak has to stand out from its surroundings to count,\n"
            "as a percentage of the tallest denoised point in the window.\n"
            "The default is 1 %.",
        )
        self.prom_var = tk.StringVar()
        self.prom_entry = ttk.Entry(self.peak_box, textvariable=self.prom_var, width=10)
        self.prom_entry.grid(row=0, column=1, padx=(6, 14))

        height_label = ttk.Label(self.peak_box, text="Height (%)")
        height_label.grid(row=0, column=2, sticky="w")
        Hovertip(
            height_label,
            "Shortest peak that is still accepted, as a percentage of the\n"
            "tallest denoised point in the window. The default is 10 %.",
        )
        self.height_var = tk.StringVar()
        self.height_entry = ttk.Entry(self.peak_box, textvariable=self.height_var, width=10)
        self.height_entry.grid(row=0, column=3, padx=(6, 10))

        self.identify_button = ttk.Button(
            self.peak_box, text="Identify peaks", command=self.identify_peaks
        )
        self.identify_button.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        for entry in (self.prom_entry, self.height_entry):
            entry.bind("<Return>", lambda event: self.identify_peaks())

        # one-peak integration is off by default: unless it is ticked, every
        # peak that passes the thresholds is identified and fitted as before
        self.single_peak_var = tk.IntVar(value=0)
        self.single_peak_check = ttk.Checkbutton(
            self.peak_box,
            text="Report Largest Peak",
            variable=self.single_peak_var,
        )
        self.single_peak_check.grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(8, 0)
        )
        Hovertip(
            self.single_peak_check,
            "When ticked, each analysis window keeps only the peak with the "
            "highest peak top, and only that peak is integrated.\n"
            "In a quantitation method the window is the component's "
            "retention-time window.\n"
            "Off by default: every peak that passes Prominence and Height is "
            "integrated.",
        )

        # 3 - exponential-gaussian fit ----------------------------------
        self.fit_box = ttk.LabelFrame(analysis, text="3 · Exponential-gaussian fit", padding=(10, 8))
        self.fit_box.grid(row=2, column=0, sticky="we", pady=(10, 0))

        # three columns: centre variation, sigma (width) and gamma (skew).
        # Each column keeps its related fields together and reads top to bottom
        # as Min / Max / Start.
        fit_meta = {key: (label, tooltip) for key, label, tooltip in FIT_FIELDS}
        groups = [
            ("Center variation",
             "How far a fitted peak centre may move from the detected one.\n"
             "Estimated from the peak width and the gap to the next peak.",
             [("variation", None)]),
            ("Sigma (× σ)",
             "Peak width, in multiples of the typical peak σ.\n"
             "Min and Max bound the width; Start is the initial value.\n"
             "σ is estimated from the widths of the identified peaks.",
             [("sigma_min", "Min"), ("sigma_max", "Max"), ("sigma_center", "Start")]),
            ("Gamma (× σ)",
             "Skew (tailing) term, in multiples of σ.\n"
             "Min and Max bound the term; Start is the initial value.",
             [("gamma_min", "Min"), ("gamma_max", "Max"), ("gamma_center", "Start")]),
        ]

        self.fit_vars = {}
        for column, (title, group_tooltip, fields) in enumerate(groups):
            group = ttk.Frame(self.fit_box)
            group.grid(
                row=0, column=column, sticky="nw",
                padx=(0, 24 if column < len(groups) - 1 else 0),
            )
            group_title = ttk.Label(
                group, text=title,
                font=(self._body_font[0], self._body_font[1], "bold"),
            )
            group_title.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
            Hovertip(group_title, group_tooltip)

            for row, (key, short_label) in enumerate(fields, start=1):
                field_label, tooltip = fit_meta[key]
                if short_label is None:
                    # the group title already names the single variation field
                    entry_column = 0
                else:
                    label_widget = ttk.Label(group, text=short_label)
                    label_widget.grid(
                        row=row, column=0, sticky="w", padx=(0, 5), pady=3
                    )
                    Hovertip(
                        label_widget,
                        f"{field_label}: {tooltip}\n"
                        "Estimated from the peaks that were identified.",
                    )
                    entry_column = 1
                var = tk.StringVar()
                entry = ttk.Entry(group, textvariable=var, width=8)
                entry.grid(row=row, column=entry_column, sticky="w", pady=3)
                self.fit_vars[key] = var

        # read-only conversion between the ×σ fields and real minutes
        self.fit_hint_var = tk.StringVar(
            value="Auto σ — · FWHM ≈ — (press Identify peaks)"
        )
        self.fit_hint = ttk.Label(
            self.fit_box, textvariable=self.fit_hint_var,
            style="Hint.TLabel", wraplength=340, justify="left",
        )
        self.fit_hint.grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))
        Hovertip(
            self.fit_hint,
            "The σ estimated from the identified peaks, and the Gaussian\n"
            "half-height width it corresponds to (FWHM ≈ 2.355 × σ).\n"
            "The Sigma/Gamma fields above are multiples of this σ.",
        )

        options = ttk.Frame(self.fit_box)
        options.grid(row=2, column=0, columnspan=3, sticky="we", pady=(10, 0))

        self.label_centres = tk.IntVar(value=0)
        self.labels_check = self._toggle(
            options, "Label peak centres", self.label_centres
        )
        Hovertip(self.labels_check, "Print every fitted peak centre above its component.")
        self.labels_check.pack(side="left")

        self.fronted_var = tk.IntVar(value=1)
        self.fronted_check = self._toggle(
            options, "Fronted peaks", self.fronted_var, onvalue=-1, offvalue=1
        )
        Hovertip(
            self.fronted_check,
            "Peaks that rise faster than they fall.\nMirrors the skew term, which is set up for tailing peaks.",
        )
        self.fronted_check.pack(side="left", padx=(18, 0))

        self.fit_button = ttk.Button(self.fit_box, text="Fit peaks", command=self.fit_peaks)
        self.fit_button.grid(row=3, column=0, columnspan=3, sticky="e", pady=(10, 0))

    def _build_results(self, parent):
        self.results_box = ttk.LabelFrame(parent, text="Fitted peaks", padding=(10, 8))
        self.results_box.grid(row=1, column=0, sticky="we", pady=(10, 0))
        self.results_box.columnconfigure(0, weight=1)

        tree_frame = ttk.Frame(self.results_box)
        tree_frame.grid(row=0, column=0, sticky="nsew")

        self.tree = GridTable(
            tree_frame, columns=("rt", "area", "sn", "pct"),
            show="headings", height=5, selectmode="browse",
        )
        # header names are centred over their columns, like the other tables
        self.tree.heading("rt", text="Retention (min)")
        self.tree.heading("area", text="Area")
        self.tree.heading("sn", text="S/N")
        self.tree.heading("pct", text="% of total area")
        self.tree.column("rt", width=110, minwidth=70, anchor="e", stretch=True)
        self.tree.column("area", width=130, minwidth=80, anchor="e", stretch=True)
        self.tree.column("sn", width=64, minwidth=44, anchor="e", stretch=False)
        self.tree.column("pct", width=100, minwidth=60, anchor="e", stretch=True)

        tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll.grid(row=0, column=1, sticky="ns")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        # buttons below the table: beside it they would eat the width the
        # table needs in the narrower column
        buttons = ttk.Frame(self.results_box)
        buttons.grid(row=1, column=0, sticky="we", pady=(8, 0))
        self.back_button = ttk.Button(buttons, text="Back to peaks", command=self.show_peaks_chart)
        self.back_button.pack(side="left")
        self.results_summary = ttk.Label(self.results_box, text="", style="Hint.TLabel")
        self.results_summary.grid(row=2, column=0, sticky="w", pady=(6, 0))

        # the panel only takes space once there are peaks to list
        self.results_box.grid_remove()

    def _build_quant_results(self):
        """The MultiQuant views under the chart, all fed by one result list."""
        # under the chart and controls, so the settings dock on the left can
        # keep the full window height
        box = ttk.LabelFrame(
            self.right_area, text="Results Table", padding=(12, 6, 12, 8)
        )
        box.grid(row=1, column=0, sticky="we", padx=12, pady=(0, 4))
        box.columnconfigure(0, weight=1)
        self.quant_box = box

        top_row = ttk.Frame(box)
        top_row.grid(row=0, column=0, sticky="we", pady=(0, 5))
        top_row.columnconfigure(0, weight=1)
        self.quant_hint_var = tk.StringVar(
            value="File > New Results Table… builds the table."
        )
        self.quant_hint_label = ttk.Label(
            top_row, textvariable=self.quant_hint_var, style="Hint.TLabel",
            wraplength=900, justify="left",
        )
        self.quant_hint_label.grid(row=0, column=0, sticky="w")
        top_row.bind(
            "<Configure>",
            lambda event: self.quant_hint_label.configure(
                wraplength=max(240, event.width - 430)
            ),
        )

        self.sci_area_check = ttk.Checkbutton(
            top_row, text="Area: scientific notation",
            variable=self.sci_area_var, command=self._apply_area_notation,
        )
        self.sci_area_check.grid(row=0, column=1, padx=(8, 0))
        Hovertip(
            self.sci_area_check,
            "Show Area and IS Area as scientific notation, always in base "
            "units (1.23e+06 rather than 1.23 M).\nAffects the results views "
            "and the fitted-peak table.",
        )

        self.quant_export_button = ttk.Button(
            top_row, text="Export Results…", command=self.export_quant_csv,
            state="disabled",
        )
        self.quant_export_button.grid(row=0, column=2, padx=(8, 0))
        Hovertip(
            self.quant_export_button,
            "Write every row of the results table to a csv file\n"
            "(MultiQuant: File > Export Results Tables).",
        )

        self.quant_tabs = ttk.Notebook(box)
        self.quant_tabs.grid(row=1, column=0, sticky="we")

        # tab order: Results Table, Peak Review, Calibration Curve, Statistics
        self._build_results_tab(self.quant_tabs)
        self._build_review_tab(self.quant_tabs)
        self._build_calibration_tab(self.quant_tabs)
        self._build_statistics_tab(self.quant_tabs)
        # bind after the tabs exist so adding them cannot fire the handler
        self.quant_tabs.bind("<<NotebookTabChanged>>", self._on_quant_tab)

        self._set_quant_buttons(False)

        # own the height so hiding the table gives the chart the space back
        box.grid_remove()

    @staticmethod
    def _quant_table(parent, columns, headings, widths, height=7):
        """A bordered table with scroll bars; returns (container, tree)."""
        frame = ttk.Frame(parent)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        text_columns = {
            "sample", "role", "level", "analyte", "component", "status",
            "used", "flags", "group",
        }
        tree = GridTable(
            frame, columns=columns, show="headings", height=height,
            selectmode="browse", filterable=True, sortable=True,
            numeric_columns=[
                key for key in columns if key not in text_columns
            ],
        )
        for key in columns:
            tree.heading(key, text=headings[key])
            anchor = "w" if key in text_columns else "e"
            tree.column(
                key, width=widths[key], minwidth=44, anchor=anchor, stretch=True
            )
        yscroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="we")
        return frame, tree

    def _build_results_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=(6, 6))
        notebook.add(tab, text="Results Table")
        tab.columnconfigure(0, weight=1)

        columns = (
            "sample", "role", "level", "analyte", "rt", "area", "sn",
            "is_rt", "is_area", "ratio", "conc", "used", "status",
        )
        headings = {
            "sample": "Sample", "role": "Sample Type", "level": "Level",
            "analyte": "Component", "rt": "RT (min)", "area": "Area",
            "sn": "S/N", "is_rt": "IS RT", "is_area": "IS Area",
            "ratio": "Area Ratio", "conc": "Calculated Conc",
            "used": "Used", "status": "Flags",
        }
        widths = {
            "sample": 130, "role": 84, "level": 44, "analyte": 130,
            "rt": 66, "area": 110, "sn": 62, "is_rt": 60, "is_area": 88,
            "ratio": 76, "conc": 100, "used": 44, "status": 130,
        }
        table, self.quant_tree = self._quant_table(tab, columns, headings, widths)
        table.grid(row=0, column=0, sticky="nsew")
        tab.rowconfigure(0, weight=1)
        self.quant_tree.bind("<<TreeviewSelect>>", self._on_quant_select)
        self.quant_tree.bind(
            "<Double-Button-1>", lambda event: self._load_quant_selected()
        )

        buttons = ttk.Frame(tab)
        buttons.grid(row=1, column=0, sticky="we", pady=(5, 0))
        self.quant_update_button = ttk.Button(
            buttons, text="Use Peak",
            command=self.use_selected_peak, state="disabled",
        )
        self.quant_update_button.pack(side="left")
        Hovertip(
            self.quant_update_button,
            "Replace the selected row with a peak fitted in the chart.\n"
            "When several peaks are fitted you pick which one to use; the\n"
            "largest share of the total area is preselected.",
        )
        self.exclude_button = ttk.Button(
            buttons, text="Exclude from Curve",
            command=lambda: self.set_row_used(False), state="disabled",
        )
        self.exclude_button.pack(side="left", padx=(6, 0))
        self.include_button = ttk.Button(
            buttons, text="Include in Curve",
            command=lambda: self.set_row_used(True), state="disabled",
        )
        self.include_button.pack(side="left", padx=(6, 0))

    def _build_review_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=(6, 6))
        notebook.add(tab, text="Peak Review")
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)

        left = ttk.Frame(tab)
        left.grid(row=0, column=0, sticky="nsw", padx=(0, 8))
        ttk.Label(left, text="Components").pack(anchor="w")
        # a long component name must not be cut off: the list starts wide and
        # scrolls horizontally as well as vertically
        combo_box = ttk.Frame(left)
        combo_box.pack(fill="both", expand=True)
        combo_box.columnconfigure(0, weight=1)
        combo_box.rowconfigure(0, weight=1)
        self.review_combo = tk.Listbox(
            combo_box, height=7, width=38, exportselection=False,
            activestyle="none", borderwidth=1, relief="solid",
            highlightthickness=0, selectbackground="#2a78d6",
            selectforeground="#ffffff",
        )
        combo_yscroll = ttk.Scrollbar(
            combo_box, orient="vertical", command=self.review_combo.yview
        )
        combo_xscroll = ttk.Scrollbar(
            combo_box, orient="horizontal", command=self.review_combo.xview
        )
        self.review_combo.configure(
            yscrollcommand=combo_yscroll.set,
            xscrollcommand=combo_xscroll.set,
        )
        self.review_combo.grid(row=0, column=0, sticky="nsew")
        combo_yscroll.grid(row=0, column=1, sticky="ns")
        combo_xscroll.grid(row=1, column=0, sticky="we")
        self.review_combo.bind("<<ListboxSelect>>", self._on_review_component)

        right = ttk.Frame(tab)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)
        columns = (
            "sample", "role", "level", "rt", "area", "sn",
            "is_rt", "is_area", "ratio", "conc", "used", "flags",
        )
        headings = {
            "sample": "Sample", "role": "Type", "level": "Level",
            "rt": "Actual RT", "area": "Area", "sn": "S/N",
            "is_rt": "IS RT", "is_area": "IS Area", "ratio": "Ratio",
            "conc": "Calculated Conc", "used": "Used", "flags": "Flags",
        }
        widths = {
            "sample": 120, "role": 66, "level": 40, "rt": 64, "area": 100,
            "sn": 58, "is_rt": 56, "is_area": 80, "ratio": 70, "conc": 92,
            "used": 42, "flags": 100,
        }
        table, self.review_tree = self._quant_table(
            right, columns, headings, widths, height=6
        )
        table.grid(row=0, column=0, sticky="nsew")
        self.review_tree.bind("<<TreeviewSelect>>", self._on_review_select)

        buttons = ttk.Frame(tab)
        buttons.grid(row=1, column=0, columnspan=2, sticky="we", pady=(5, 0))
        self.review_prev_button = ttk.Button(
            buttons, text="‹ Prev", width=8,
            command=lambda: self._review_step(-1),
        )
        self.review_prev_button.pack(side="left")
        self.review_next_button = ttk.Button(
            buttons, text="Next ›", width=8,
            command=lambda: self._review_step(1),
        )
        self.review_next_button.pack(side="left", padx=(4, 8))
        self.not_found_button = ttk.Button(
            buttons, text="Set Peak to 'Not Found'",
            command=self.set_peak_not_found,
        )
        self.not_found_button.pack(side="left")
        self.review_use_button = ttk.Button(
            buttons, text="Use Peak", command=self.use_selected_peak
        )
        self.review_use_button.pack(side="left", padx=(6, 0))
        self.update_component_button = ttk.Button(
            buttons, text="Update Method for Component",
            command=self.update_component_method,
        )
        self.update_component_button.pack(side="left", padx=(6, 0))
        self.revert_button = ttk.Button(
            buttons, text="Revert to Method",
            command=self.revert_peak,
        )
        self.revert_button.pack(side="left", padx=(6, 0))
        Hovertip(
            self.not_found_button,
            "Clear the integration of this sample and component.\n"
            "The row stays in the table and is left out of the curve.",
        )
        Hovertip(
            self.update_component_button,
            "Apply the window and fit settings on screen to this component\n"
            "in every sample (MultiQuant: Update Quantitation Method for Component).",
        )

    def _build_calibration_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=(6, 6))
        notebook.add(tab, text="Calibration Curve")
        tab.columnconfigure(1, weight=1)

        controls = ttk.Frame(tab)
        controls.grid(row=0, column=0, columnspan=2, sticky="we", pady=(0, 5))
        ttk.Label(controls, text="Component").pack(side="left")
        self.calibration_combo = ttk.Combobox(
            controls, state="readonly", width=24
        )
        self.calibration_combo.pack(side="left", padx=(5, 12))
        self.calibration_combo.bind(
            "<<ComboboxSelected>>", self._on_calibration_component
        )
        ttk.Checkbutton(
            controls, text="Show QCs", variable=self._show_qcs,
            command=self._redraw_calibration,
        ).pack(side="left")
        ttk.Checkbutton(
            controls, text="Show legend", variable=self._show_legend,
            command=self._redraw_calibration,
        ).pack(side="left", padx=(10, 0))

        # Fit and weighting for the selected component only; changing them
        # refits this curve and recalculates every concentration without
        # re-integrating any chromatogram.
        curve_controls = ttk.Frame(tab)
        curve_controls.grid(
            row=1, column=0, columnspan=2, sticky="we", pady=(0, 5)
        )
        ttk.Label(curve_controls, text="Fit").pack(side="left")
        self.calibration_fit_combo = ttk.Combobox(
            curve_controls, state="readonly", width=22,
            values=[
                quantitation.CURVE_LABELS[mode]
                for mode in quantitation.CURVE_MODES
            ],
        )
        self.calibration_fit_combo.pack(side="left", padx=(5, 12))
        self.calibration_fit_combo.bind(
            "<<ComboboxSelected>>", self._on_calibration_curve_changed
        )
        ttk.Label(curve_controls, text="Weighting").pack(side="left")
        self.calibration_weight_combo = ttk.Combobox(
            curve_controls, state="readonly", width=10,
            values=[
                quantitation.WEIGHT_LABELS[weight]
                for weight in quantitation.WEIGHTS
            ],
        )
        self.calibration_weight_combo.pack(side="left", padx=(5, 12))
        self.calibration_weight_combo.bind(
            "<<ComboboxSelected>>", self._on_calibration_curve_changed
        )
        self.calibration_default_button = ttk.Button(
            curve_controls, text="Use method default",
            command=self._use_method_calibration, state="disabled",
        )
        self.calibration_default_button.pack(side="left")
        Hovertip(
            self.calibration_fit_combo,
            "Fit model for the selected component.\n"
            "Other components keep their own model.",
        )
        Hovertip(
            self.calibration_weight_combo,
            "Weighting for the selected component.\n"
            "Other components keep their own weighting.",
        )
        Hovertip(
            self.calibration_default_button,
            "Drop this component's override and use the method-wide Fit and\n"
            "Weighting set on the method page.",
        )

        columns = (
            "sample", "role", "level", "nominal", "response",
            "conc", "re", "used",
        )
        headings = {
            "sample": "Sample", "role": "Type", "level": "Level",
            "nominal": "Nominal Conc", "response": "Area Ratio",
            "conc": "Calculated Conc", "re": "%RE", "used": "Used",
        }
        widths = {
            "sample": 140, "role": 76, "level": 46, "nominal": 96,
            "response": 96, "conc": 106, "re": 64, "used": 44,
        }
        table, self.calibration_tree = self._quant_table(
            tab, columns, headings, widths, height=6
        )
        table.grid(row=2, column=0, columnspan=2, sticky="nsew")
        tab.rowconfigure(2, weight=1)
        self.calibration_tree.bind(
            "<<TreeviewSelect>>", self._on_calibration_select
        )

        # points can be removed or restored right where the curve is read
        buttons = ttk.Frame(tab)
        buttons.grid(row=3, column=0, columnspan=2, sticky="we", pady=(5, 0))
        self.calibration_exclude_button = ttk.Button(
            buttons, text="Exclude Point",
            command=lambda: self.set_calibration_used(False),
            state="disabled",
        )
        self.calibration_exclude_button.pack(side="left")
        self.calibration_include_button = ttk.Button(
            buttons, text="Include Point",
            command=lambda: self.set_calibration_used(True),
            state="disabled",
        )
        self.calibration_include_button.pack(side="left", padx=(6, 0))
        Hovertip(
            self.calibration_exclude_button,
            "Excluding a standard keeps its calculated concentration.",
        )
        self.calibration_apply_button = ttk.Button(
            buttons, text="Apply to all samples",
            command=self._apply_calibration_settings, state="disabled",
        )
        self.calibration_apply_button.pack(side="right")
        Hovertip(
            self.calibration_apply_button,
            "Refit the selected component and recalculate every sample's "
            "concentration with the current Fit/Weighting.",
        )
        self.calibration_save_button = ttk.Button(
            buttons, text="Save method…",
            command=self._save_calibration_method, state="disabled",
        )
        self.calibration_save_button.pack(side="right", padx=(0, 6))
        Hovertip(
            self.calibration_save_button,
            "Save the method, including each component's Fit/Weighting, so the "
            "settings are reused on the next run.",
        )

    def _build_statistics_tab(self, notebook):
        tab = ttk.Frame(notebook, padding=(6, 6))
        notebook.add(tab, text="Statistics")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        controls = ttk.Frame(tab)
        controls.grid(row=0, column=0, sticky="we", pady=(0, 5))
        ttk.Label(controls, text="Sample grouping").pack(side="left")
        self.stat_grouping_combo = ttk.Combobox(
            controls, state="readonly", width=22,
            values=list(quantitation.STAT_GROUPINGS.values()),
        )
        self.stat_grouping_combo.set(
            quantitation.STAT_GROUPINGS["level"]
        )
        self.stat_grouping_combo.pack(side="left", padx=(5, 12))
        self.stat_grouping_combo.bind(
            "<<ComboboxSelected>>", lambda event: self._refresh_statistics()
        )
        ttk.Label(controls, text="Metric").pack(side="left")
        self.stat_metric_combo = ttk.Combobox(
            controls, state="readonly", width=24,
            values=list(quantitation.STAT_METRICS.values()),
        )
        self.stat_metric_combo.set(
            quantitation.STAT_METRICS["concentration"]
        )
        self.stat_metric_combo.pack(side="left", padx=(5, 0))
        self.stat_metric_combo.bind(
            "<<ComboboxSelected>>", lambda event: self._refresh_statistics()
        )

        columns = (
            "component", "group", "n", "mean", "sd", "cv", "nominal", "accuracy",
        )
        headings = {
            "component": "Component", "group": "Group", "n": "N",
            "mean": "Mean", "sd": "SD", "cv": "%CV",
            "nominal": "Nominal", "accuracy": "Accuracy (%RE)",
        }
        widths = {
            "component": 130, "group": 120, "n": 40, "mean": 90,
            "sd": 80, "cv": 60, "nominal": 90, "accuracy": 100,
        }
        table, self.statistics_tree = self._quant_table(
            tab, columns, headings, widths, height=6
        )
        table.grid(row=1, column=0, sticky="nsew")

    def _build_status(self):
        status = ttk.Frame(self.root)
        status.grid(row=3, column=0, sticky="we", pady=(8, 6))
        status.columnconfigure(0, weight=1)

        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(status, textvariable=self.status_var, style="Status.TLabel").grid(
            row=0, column=0, sticky="we"
        )
        self.progress = ttk.Progressbar(status, mode="indeterminate", length=160)
        self.progress.grid(row=0, column=1, padx=(0, 12))
        self.progress.grid_remove()

        self.cancel_button = ttk.Button(
            status, text="Cancel", width=8, command=self.cancel_conversion
        )
        self.cancel_button.grid(row=0, column=2)
        self.cancel_button.grid_remove()

    def _bind_shortcuts(self):
        self.root.bind("<Control-o>", lambda event: self.open_data())
        self.root.bind("<Control-n>", lambda event: self.new_results_table())
        self.root.bind("<Control-m>", lambda event: self.open_method())
        self.root.bind("<Control-e>", lambda event: self.export_quant_csv())
        self.root.bind("<F5>", lambda event: self.update_window())
        # only act when no text field or its own arrow-key list has the focus,
        # so the caret and the result selection keep working
        self.root.bind("<Left>", lambda event: self._batch_arrow(event, -1))
        self.root.bind("<Right>", lambda event: self._batch_arrow(event, 1))

    def _batch_arrow(self, event, delta):
        if not self._batch_runs:
            return None
        try:
            focused = self.root.focus_get()
        except (KeyError, tk.TclError):
            focused = None
        if isinstance(
            focused,
            (tk.Entry, ttk.Entry, ttk.Combobox, ttk.Spinbox, tk.Text,
             tk.Listbox),
        ) or GridTable.owns(focused):
            return None
        self._batch_step(delta)
        return "break"

    # ------------------------------------------------------------- workflow
    def open_file(self):
        if self._conversion_job is not None:
            return
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Select a chromatogram or raw instrument file",
            filetypes=FILE_TYPES,
        )
        if not path:
            return

        if raw_conversion.is_raw_source(path):
            # Thermo .raw files and AB SCIEX .wiff pairs are single files;
            # Waters .raw folders are handled by the folder choice
            self.start_raw_import(path)
        else:
            self._open_chromatogram_file(path)

    # ------------------------------------------------- raw -> mzML conversion
    def open_raw_folder(self):
        """
        Pick a folder of raw datasets.  Waters .raw is a folder, not a file,
        and an acquisition folder holds one of them per sample, so the whole
        folder can be converted into one multi-sample dataset.
        """
        if self._conversion_job is not None:
            return
        folder = filedialog.askdirectory(
            parent=self.root,
            title="Select a folder with raw instrument data",
            mustexist=True,
        )
        if not folder:
            return

        try:
            sources = raw_conversion.scan_raw_sources(folder)
        except Exception as err:
            messagebox.showerror("Cannot scan folder", str(err), parent=self.root)
            return

        if not sources:
            # no instrument raw data: the folder may hold mzML or text exports
            candidates = self._chromatogram_candidates(folder)
            if not candidates:
                messagebox.showwarning(
                    "No data found",
                    "No Thermo .raw file, AB SCIEX .wiff pair, Waters .raw folder, "
                    "Agilent/Bruker .d folder, mzML or text chromatogram was found "
                    f"under:\n\n{folder}",
                    parent=self.root,
                )
                return
            index = 0
            if len(candidates) > 1:
                index = choose_from_list(
                    [
                        f"{path.name}  ·  {path.parent}" for path in candidates
                    ],
                    self.root,
                    title="Select chromatogram",
                    heading=f"{len(candidates)} chromatogram(s) found",
                    prompt="Pick the file to analyse.",
                )
                if index is None:
                    return
            self._open_chromatogram_file(candidates[index])
            return

        index = 0
        if len(sources) > 1:
            # a Waters acquisition folder holds one .raw folder per sample, so
            # converting the folder as a whole gives a multi-sample dataset;
            # a single dataset can still be picked instead
            labels = [
                f"All {len(sources)} datasets (one multi-sample dataset)"
            ]
            labels += [raw_conversion.describe_source(path) for path in sources]
            index = choose_from_list(
                labels, self.root,
                title="Select raw data",
                heading=f"{len(sources)} raw datasets found",
                prompt=(
                    "Convert the whole folder as one multi-sample dataset, or "
                    "pick one dataset to convert and analyse."
                ),
            )
            if index is None:
                return
            if index == 0:
                self.start_raw_import([str(path) for path in sources])
                return
            index -= 1

        self.start_raw_import(str(sources[index]))

    def _chromatogram_candidates(self, folder) -> list[Path]:
        """mzML and text chromatograms under a folder, ignoring raw datasets."""
        found = []
        for pattern in ("*.mzML", "*.mzml", "*.txt", "*.csv"):
            found += [path for path in Path(folder).rglob(pattern) if path.is_file()]
        unique = {path.resolve(): path for path in found}
        return sorted(unique.values(), key=lambda path: (path.name.lower(), str(path)))

    def _open_chromatogram_file(self, path):
        """Load an already-converted chromatogram chosen inside a folder."""
        path = Path(path)
        if peak_analysis.is_mzml(path):
            self._load_mzml(str(path), path.stem)
            return
        try:
            entries = peak_analysis.make_entry(path, {"Name": "trace"})
        except Exception as err:
            messagebox.showerror(
                "Cannot read file", f"{path.name}\n\n{err}", parent=self.root
            )
            return
        frame = pd.DataFrame(entries)
        self._load_trace(frame["Time"], frame["Value"], path.stem, path.name)

    def open_data(self):
        """
        The single way into the app: choose a converted dataset, sample and
        peak, or open a new file or folder and let the type be detected.
        """
        if self._conversion_job is not None:
            return

        datasets = raw_conversion.list_converted()

        dialog = tk.Toplevel(self.root)
        dialog.title("Open data")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.geometry("1180x580")
        dialog.minsize(900, 460)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1)

        header = ttk.Frame(dialog, padding=(16, 14, 16, 6))
        header.grid(row=0, column=0, sticky="we")
        ttk.Label(
            header, text="Open a file, a folder, or data converted earlier",
            font=("", 12, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            header,
            text=(
                "mzML, HPLC text exports, Thermo .raw, AB SCIEX .wiff, Waters .raw "
                "folders and Agilent/Bruker .d folders are recognised automatically."
            ),
            foreground="#898781",
        ).pack(anchor="w")
        ttk.Label(
            header,
            text=f"Converted files: {raw_conversion.default_output_dir()}",
            style="Hint.TLabel",
        ).pack(anchor="w")

        body = ttk.Frame(dialog, padding=(16, 4, 16, 4))
        body.grid(row=1, column=0, sticky="nsew")
        for column in range(3):
            body.columnconfigure(column, weight=1, uniform="browser")
        body.rowconfigure(0, weight=1)

        def make_list(parent, title, column):
            frame = ttk.LabelFrame(parent, text=title, padding=(8, 6))
            frame.grid(
                row=0, column=column, sticky="nsew",
                padx=(0, 8) if column < 2 else 0,
            )
            frame.rowconfigure(0, weight=1)
            frame.columnconfigure(0, weight=1)
            listbox = tk.Listbox(
                frame,
                height=18,
                activestyle="none",
                exportselection=False,
                borderwidth=1,
                relief="solid",
                highlightthickness=0,
                selectbackground="#2a78d6",
                selectforeground="#ffffff",
            )
            scrollbar = ttk.Scrollbar(frame, orient="vertical", command=listbox.yview)
            # transitions are long ("SRM SIC Q1=… Q3=… function=…"), so the list
            # needs to scroll sideways as well
            xscrollbar = ttk.Scrollbar(frame, orient="horizontal", command=listbox.xview)
            listbox.configure(
                yscrollcommand=scrollbar.set, xscrollcommand=xscrollbar.set
            )
            listbox.grid(row=0, column=0, sticky="nsew")
            scrollbar.grid(row=0, column=1, sticky="ns")
            xscrollbar.grid(row=1, column=0, sticky="we")
            return listbox

        dataset_list = make_list(body, "1 · Converted raw data", 0)
        sample_list = make_list(body, "2 · Sample (mzML)", 1)
        peak_list = make_list(body, "3 · Compound / peak", 2)

        footer = ttk.Frame(dialog, padding=(16, 6, 16, 12))
        footer.grid(row=2, column=0, sticky="we")
        footer.columnconfigure(0, weight=1)
        hint_var = tk.StringVar(value=f"{len(datasets)} converted dataset(s)")
        ttk.Label(footer, textvariable=hint_var, style="Hint.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        button_row = ttk.Frame(footer)
        button_row.grid(row=0, column=1, sticky="e")

        cache = {"datasets": list(datasets), "files": [], "traces": [], "path": None}
        trace_cache = {}
        result = {"path": None, "index": None, "browse": None}

        def select_first(listbox):
            if listbox.size():
                listbox.selection_clear(0, "end")
                listbox.selection_set(0)
                listbox.activate(0)
                listbox.see(0)

        def on_sample(event=None):
            selection = sample_list.curselection()
            if not selection:
                return
            path = cache["files"][selection[0]]
            cache["path"] = path
            peak_list.delete(0, "end")
            cache["traces"] = []
            hint_var.set(f"Reading chromatograms from {path.name}…")
            dialog.configure(cursor="watch")
            dialog.update_idletasks()
            try:
                entries = trace_cache.get(path)
                if entries is None:
                    entries = peak_analysis.list_mzml_traces(str(path))
                    trace_cache[path] = entries
            except Exception as err:
                cache["path"] = None
                peak_list.insert("end", "(chromatograms could not be read)")
                hint_var.set(f"{path.name}: {err}")
                dialog.configure(cursor="")
                return
            cache["traces"] = entries
            for label, _index in entries:
                peak_list.insert("end", label)
            select_first(peak_list)
            table = self._compound_table
            names = f" · compounds: {table.path.name}" if table is not None else ""
            hint_var.set(
                f"{len(entries)} peak(s) in {path.name} · "
                f"TIC/BPC are listed first{names}"
            )
            dialog.configure(cursor="")

        def on_dataset(event=None):
            selection = dataset_list.curselection()
            if not selection:
                return
            dataset = cache["datasets"][selection[0]]
            cache["files"] = list(dataset.files)
            sample_list.delete(0, "end")
            peak_list.delete(0, "end")
            cache["traces"] = []
            cache["path"] = None
            for path in cache["files"]:
                sample_list.insert("end", path.name)
            select_first(sample_list)
            on_sample()

        def on_peak(event=None):
            selection = peak_list.curselection()
            if selection:
                hint_var.set(f"Selected peak: {peak_list.get(selection[0])}")

        def fill_datasets(preferred=0):
            dataset_list.delete(0, "end")
            for dataset in cache["datasets"]:
                count = len(dataset.files)
                suffix = f" · {count} samples" if count != 1 else ""
                dataset_list.insert("end", dataset.label + suffix)
            if not cache["datasets"]:
                cache["files"] = []
                cache["traces"] = []
                cache["path"] = None
                sample_list.delete(0, "end")
                peak_list.delete(0, "end")
                hint_var.set("No converted data left in the cache.")
                return
            index = min(max(preferred, 0), len(cache["datasets"]) - 1)
            dataset_list.selection_clear(0, "end")
            dataset_list.selection_set(index)
            dataset_list.activate(index)
            dataset_list.see(index)
            on_dataset()

        def remove_cached():
            selection = dataset_list.curselection()
            if not selection:
                return
            dataset = cache["datasets"][selection[0]]
            size = sum(path.stat().st_size for path in dataset.files if path.exists())
            if not messagebox.askyesno(
                "Remove cached mzML",
                f"Delete the converted copies for\n{dataset.label}?\n\n"
                f"{len(dataset.files)} mzML file(s), {size / 1024 ** 2:.1f} MB.\n"
                "The original raw data is not touched.",
                parent=dialog,
            ):
                return
            try:
                raw_conversion.remove_converted(dataset)
            except (OSError, ValueError) as err:
                messagebox.showerror("Could not remove", str(err), parent=dialog)
                return
            cache["datasets"] = raw_conversion.list_converted()
            fill_datasets(selection[0])

        def load_selected(event=None):
            selection = peak_list.curselection()
            if not selection or cache["path"] is None:
                return
            if selection[0] >= len(cache["traces"]):
                return  # the read failed and only a placeholder is listed
            _label, index = cache["traces"][selection[0]]
            result["path"] = cache["path"]
            result["index"] = index
            dialog.destroy()

        def browse(kind):
            result["browse"] = kind
            dialog.destroy()

        def choose_table():
            if self.upload_compound_table() is None:
                return
            trace_cache.clear()
            on_sample()

        ttk.Button(button_row, text="Close", command=dialog.destroy).pack(side="right")
        ttk.Button(button_row, text="Load", style="Accent.TButton", command=load_selected).pack(
            side="right", padx=(0, 8)
        )
        ttk.Button(button_row, text="Remove cached…", command=remove_cached).pack(
            side="right", padx=(0, 8)
        )
        ttk.Button(
            button_row, text="Open file…", command=lambda: browse("file")
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            button_row, text="Open folder…", command=lambda: browse("folder")
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            button_row, text="Upload compound table…", command=choose_table
        ).pack(side="right", padx=(0, 8))

        dataset_list.bind("<<ListboxSelect>>", on_dataset)
        sample_list.bind("<<ListboxSelect>>", on_sample)
        peak_list.bind("<<ListboxSelect>>", on_peak)
        peak_list.bind("<Double-Button-1>", load_selected)
        dialog.bind("<Return>", load_selected)
        dialog.bind("<Escape>", lambda event: dialog.destroy())

        fill_datasets(0)
        sample_list.focus_set()

        self.root.wait_window(dialog)
        if result["browse"] == "file":
            self.open_file()
        elif result["browse"] == "folder":
            self.open_raw_folder()
        elif result["path"] is not None:
            path = Path(result["path"])
            self._load_mzml(str(path), path.stem, trace_index=result["index"])

    # -------------------------------------------------------- compound names
    def _compound_name_start_dir(self):
        if self._compound_name_dir is not None:
            return str(self._compound_name_dir)
        root = Path(__file__).resolve().parents[2]
        data = root / "Data"
        return str(data if data.is_dir() else Path.home())

    def upload_compound_table(self, path=None):
        """
        Upload the CSV that names Waters/Thermo transitions by compound.

        The table is matched against each chromatogram's precursor and product
        m/z, so the compound name appears in the compound list, the quick
        switch and the method pane.  AB SCIEX ids already carry a name; the
        table is then only a fallback for transitions it recognises.
        """
        if path is None:
            chosen = filedialog.askopenfilename(
                parent=self.root,
                title="Upload a compound table",
                initialdir=self._compound_name_start_dir(),
                filetypes=[
                    ("Compound tables", "*.csv *.txt"),
                    ("All files", "*.*"),
                ],
            )
            if not chosen:
                return None
            path = chosen
        try:
            table = compound_names.load(path)
        except (OSError, ValueError) as err:
            messagebox.showerror(
                "Cannot read the compound table",
                f"{Path(path).name}\n\n{err}",
                parent=self.root,
            )
            return None
        self._apply_compound_table(table)
        return table

    def clear_compound_table(self):
        self._apply_compound_table(None)

    def _apply_compound_table(self, table):
        """Use ``table`` - or None - everywhere a chromatogram is labelled."""
        self._compound_table = table
        if table is not None:
            self._compound_name_dir = Path(table.path).parent
        peak_analysis.set_compound_table(table)
        # the cached traces carry the old labels, so drop them
        self._mzml_cache.clear()
        if self._method_dock is not None:
            self._method_dock.compound_names_changed()
        self._refresh_quick_labels()
        if table is None:
            self.set_status(
                "Compound table cleared; chromatograms keep their vendor labels."
            )
        else:
            self.set_status(
                f"Compound table uploaded: {len(table)} row(s) from "
                f"{table.path.name}."
            )

    def _refresh_quick_labels(self):
        """Re-label the header switchers after the compound table changed."""
        if self._quick_path is None:
            return
        index = max(0, self.quick_compound_combo.current())
        try:
            traces = self._read_mzml_cached(Path(self._quick_path))
        except Exception:
            return
        self._set_quick_context(Path(self._quick_path), traces, index)

    # ------------------------------------------------------- quick switching
    def _set_quick_switch_visible(self, visible):
        """The Quick switch row belongs to the single-trace peak view."""
        for widget in getattr(self, "_quick_switch_widgets", ()):
            try:
                if visible:
                    widget.grid()
                else:
                    widget.grid_remove()
            except tk.TclError:
                pass

    def _clear_quick_context(self):
        self._set_quick_switch_visible(False)
        self._quick_files = []
        self._quick_path = None
        self._quick_traces = []
        self._quick_data = []
        self._chart_source = None
        self.quick_sample_var.set("")
        self.quick_compound_var.set("")
        self.quick_sample_combo.configure(values=[], state="disabled")
        self.quick_compound_combo.configure(values=[], state="disabled")

    def _set_quick_context(self, path, traces, index):
        """Fill the two header switchers from the file that was just loaded."""
        path = Path(path)
        files = [path]
        try:
            target = path.resolve()
            for dataset in raw_conversion.list_converted():
                if any(file.resolve() == target for file in dataset.files):
                    files = list(dataset.files)
                    break
        except OSError:
            pass

        labels = [trace[0] for trace in traces]
        if not labels:
            self._clear_quick_context()
            return
        if not self._quant_mode:
            self._set_quick_switch_visible(True)
        index = max(0, min(int(index), len(labels) - 1))
        self._quick_files = files
        self._quick_path = path
        self._quick_traces = [(label, i) for i, label in enumerate(labels)]
        self._quick_data = traces
        try:
            self._chart_source = (path.resolve(), index)
        except OSError:
            self._chart_source = (path, index)

        self.quick_sample_combo.configure(
            values=[file.name for file in files], state="readonly"
        )
        self.quick_sample_var.set(path.name)
        self.quick_compound_combo.configure(values=labels, state="readonly")
        self.quick_compound_var.set(labels[index])

    def _analysis_state(self) -> dict:
        """The window and detection settings a switch should carry over."""
        return {
            "start": self.start_var.get(),
            "end": self.end_var.get(),
            "smoothing": self.smooth_var.get(),
            "lambda": self.lambda_var.get(),
            "prominence": self.prom_var.get(),
            "height": self.height_var.get(),
        }

    def chart_source(self):
        """(mzML path, trace index) of the trace on screen, or None."""
        return self._chart_source

    def chart_settings(self):
        """
        Snapshot the window, detection and fit controls as batch settings.

        The method pane stores this per analyte (Use chart settings), so the
        integration tuned on the representative sample can be replayed on
        every other sample.  Returns None after showing what is wrong.
        """
        if self.time is None:
            return None
        if str(self.start_var.get()).strip():
            start = self._read_number(self.start_var, "Start time")
            if start is None:
                return None
        else:
            start = float(self.time.min())
        if str(self.end_var.get()).strip():
            end = self._read_number(self.end_var, "End time")
            if end is None:
                return None
        else:
            end = float(self.time.max())
        if end <= start:
            messagebox.showerror(
                "Invalid window",
                "The end time has to be after the start time.",
                parent=self.root,
            )
            return None

        ok, smoothing = self._read_optional_number(
            self.smooth_var, "Smoothing", integer=True
        )
        if not ok:
            return None
        if smoothing is not None and smoothing > 1 and smoothing % 2 == 0:
            smoothing += 1  # a centred moving average needs an odd window
        ok, lamba = self._read_optional_number(self.lambda_var, "Baseline λ")
        if not ok:
            return None
        prominence = self._read_number(self.prom_var, "Prominence (%)")
        if prominence is None:
            return None
        height = self._read_number(self.height_var, "Height (%)")
        if height is None:
            return None

        params = {}
        for key, label, _ in FIT_FIELDS:
            value = self._read_number(self.fit_vars[key], label)
            if value is None:
                return None
            params[key] = value

        return batch.BatchSettings(
            start=float(start),
            end=float(end),
            smoothing=smoothing,
            lamba=1e10 if lamba is None else lamba,
            prominence_percent=prominence,
            height_percent=height,
            fronted=bool(self.fronted_var.get() == -1),
            single_peak=bool(self.single_peak_var.get()),
            **params,
        )

    def _restore_after_switch(self, state):
        """Re-apply the previous window and detection settings to the new trace."""
        if self.time is None:
            return
        try:
            start = float(state.get("start") or self.time.min())
            end = float(state.get("end") or self.time.max())
        except ValueError:
            start, end = float(self.time.min()), float(self.time.max())
        start = max(start, float(self.time.min()))
        end = min(end, float(self.time.max()))
        if end <= start:
            start, end = float(self.time.min()), float(self.time.max())

        self.start_var.set(f"{start:g}")
        self.end_var.set(f"{end:g}")
        for key, var in (
            ("smoothing", self.smooth_var), ("lambda", self.lambda_var),
            ("prominence", self.prom_var), ("height", self.height_var),
        ):
            if state.get(key):
                var.set(state[key])
        self.update_window()
        if self.denoised is not None:
            self.identify_peaks()

    def _quick_switch_sample(self, event=None):
        index = self.quick_sample_combo.current()
        if index < 0 or index >= len(self._quick_files):
            return
        path = self._quick_files[index]
        if self._quick_path is not None and path.resolve() == self._quick_path.resolve():
            return

        wanted = self.quick_compound_var.get()
        try:
            entries = peak_analysis.list_mzml_traces(str(path))
        except Exception as err:
            messagebox.showerror(
                "Cannot switch sample", f"{path.name}\n\n{err}", parent=self.root
            )
            self.quick_sample_var.set(self._quick_path.name if self._quick_path else "")
            return
        chosen = next(
            (trace_index for label, trace_index in entries if label == wanted),
            None,
        )
        if chosen is None:
            # labels can differ between samples when a vendor writes a
            # transition slightly differently; the chromatogram order does not
            position = self.quick_compound_combo.current()
            if 0 <= position < len(self._quick_traces):
                chosen = self._quick_traces[position][1]
            else:
                chosen = 0
        state = self._analysis_state()
        if self._load_mzml(str(path), path.stem, trace_index=chosen):
            self._restore_after_switch(state)

    def _quick_switch_compound(self, event=None):
        if self._quick_path is None:
            return
        index = self.quick_compound_combo.current()
        if index < 0 or index >= len(self._quick_traces):
            return
        if index >= len(self._quick_data):
            # the cached traces are gone; read the file again
            state = self._analysis_state()
            if self._load_mzml(
                str(self._quick_path), self._quick_path.stem,
                trace_index=self._quick_traces[index][1],
            ):
                self._restore_after_switch(state)
            return

        path, data = self._quick_path, self._quick_data
        state = self._analysis_state()
        label, times, values = data[index]
        # switching compound does not touch the file, so reuse the traces
        # instead of reading the mzML again
        name = f"{path.stem} - {label}"
        if self._load_trace(times, values, name, f"{path.name} · {label}"):
            self._set_quick_context(path, data, index)
            self._restore_after_switch(state)

    # ---------------------------------------------------------- quantitation
    def open_method(self):
        """Open the method/batch dock beside the chart and the results grid."""
        if self._conversion_job is not None:
            return
        if self._method_dock is not None:
            # the dock and its results outlive a visit; bring them back as-is
            self._method_dock.refresh_datasets()
            self._show_quant_view()
            return
        if not raw_conversion.list_converted():
            answer = messagebox.askyesno(
                "No converted data",
                "The method needs a converted dataset.\n\n"
                "There are no mzML files in the conversion folder yet.\n"
                "Open raw instrument data now?",
                parent=self.root,
            )
            if answer:
                self.open_raw_folder()
            return

        initial = {
            "smoothing": self.smooth_var.get().strip() or "auto",
            "lambda": self.lambda_var.get().strip() or "1e10",
            "prominence": self.prom_var.get().strip() or "1",
            "height": self.height_var.get().strip() or "30",
            "fronted": bool(self.fronted_var.get() == -1),
            "single_peak": bool(self.single_peak_var.get()),
        }
        from plx.app.method_wizard import MethodDock

        if self._method_host is None:
            self._method_host = ttk.Frame(self.main_pane)
            self._method_host.columnconfigure(0, weight=1)
            self._method_host.rowconfigure(0, weight=1)
        self._method_dock = MethodDock(self._method_host, self, initial)
        self._method_dock.top.grid(row=0, column=0, sticky="nsew")
        self._show_quant_view()

    def new_results_table(self):
        """File > New Results Table: restart the MultiQuant wizard."""
        if self._conversion_job is not None:
            return
        if self._method_dock is None:
            self.open_method()
            return
        if self._quant_results and not messagebox.askyesno(
            "New Results Table",
            "Start a new Results Table?\n\n"
            "The results currently in the table will be cleared. "
            "The method can be saved first with Edit > Save Quantitation Method….",
            parent=self.root,
        ):
            return
        self._method_dock.new_results_table()
        self._show_quant_view()
        self._quant_view = "results"
        try:
            self.quant_tabs.select(0)
        except tk.TclError:
            pass
        self.set_status(
            "New Results Table: choose the samples, then follow the wizard."
        )

    def import_method(self):
        """File > Import Quantitation Method."""
        if self._conversion_job is not None:
            return
        if self._method_dock is None:
            self.open_method()
        if self._method_dock is not None:
            self._method_dock._load_method()

    def modify_method(self):
        """Edit > Modify Results Table Method."""
        if self._method_dock is None:
            self.open_method()
        if self._method_dock is not None:
            self._method_dock._reopen_integration()
            self.set_status("Modify the method, then press Finish to rebuild the table.")

    def save_method(self):
        """Edit > Save Quantitation Method."""
        if self._method_dock is None:
            self.open_method()
        if self._method_dock is not None:
            self._method_dock._save_method()

    def _show_quant_view(self):
        """Add the method pane and the results views; the chart stays in place."""
        self._set_quick_switch_visible(False)
        self._set_method_visible(True)
        self._quant_mode = True
        # while the wizard is being filled in, the settings dock uses the whole
        # left side; the results views appear only once Finish builds the table
        if self._quant_results:
            self.quant_box.grid()
            try:
                # Results Table is the first tab and the default view
                self.quant_tabs.select(0)
            except tk.TclError:
                pass
        else:
            self.quant_box.grid_remove()
        self.root.title("Peak Layer eXtractor — Results Table")
        self.set_status(
            "Results Table. Use the wizard to define the method, then press "
            "Finish to build the table and review peaks, the curve and statistics."
        )
        self._ensure_quant_width()

    def _set_method_visible(self, visible):
        """Put the settings dock in the outer pane, or take it out again."""
        if self._method_host is None:
            return
        if visible and not self._method_visible:
            # ``width`` is only the starting width: the sash beside the dock
            # stays draggable, and the last dragged width is reused next time
            self.main_pane.add(
                self._method_host,
                before=self.right_area,
                minsize=self.METHOD_MIN_WIDTH,
                width=max(self.METHOD_MIN_WIDTH, self._method_width),
                stretch="never",
            )
            self._method_visible = True
        elif not visible and self._method_visible:
            try:
                self.main_pane.forget(self._method_host)
            except tk.TclError:
                pass
            self._method_visible = False
        self.method_toggle_button.configure(
            text="◀ Settings" if self._method_visible else "▶ Settings",
            state="normal" if self._method_dock is not None else "disabled",
        )

    def toggle_method_dock(self):
        """Collapse or expand the settings dock without closing the table."""
        if self._method_dock is None:
            self.open_method()
            return
        if self._method_visible:
            self._set_method_visible(False)
        elif self._quant_mode:
            self._set_method_visible(True)
        else:
            self._show_quant_view()

    def show_quant_results(self):
        """Reveal the results views under the chart after Finish."""
        if not self._quant_mode:
            return
        self.quant_box.grid()
        self._ensure_quant_width()

    def hide_quant_results(self):
        """Hide the results views while a method is being set up."""
        self.quant_box.grid_remove()

    def _on_sash_release(self, event=None):
        """After a sash drag, remember the wizard width for the next visit."""
        if self._quant_mode:
            self.root.after_idle(self._remember_method_width)

    def _remember_method_width(self, event=None):
        """Keep the width the user dragged the wizard pane to."""
        if not self._quant_mode or self._method_host is None:
            return
        try:
            if not self._method_host.winfo_ismapped():
                return
            width = self._method_host.winfo_width()
        except tk.TclError:
            return
        if width > 1:
            self._method_width = width

    def _ensure_quant_width(self):
        """Make room for dock + chart + controls, without shrinking the window."""
        try:
            self.root.update_idletasks()
            screen_w = self.root.winfo_screenwidth()
            screen_h = self.root.winfo_screenheight()
            target = min(1500, max(1100, screen_w - 80))
            if self.root.winfo_width() >= target:
                return
            height = max(self.root.winfo_height(), 900)
            left = max(0, (screen_w - target) // 2)
            top = max(0, (screen_h - height) // 3)
            self.root.geometry(f"{target}x{height}+{left}+{top}")
        except tk.TclError:
            pass

    def close_method(self):
        """Remove the dock and the result grid; the method and results stay."""
        self._cancel_quant_load()
        self._set_method_visible(False)
        self.quant_box.grid_remove()
        self._quant_mode = False
        if self.time is not None and self._quick_path is not None:
            self._set_quick_switch_visible(True)
        self.root.title(
            f"Peak Layer eXtractor — {self.sample_name}"
            if self.sample_name else "Peak Layer eXtractor"
        )
        self.set_status(
            "Ready. Open a chromatogram to begin."
            if self.time is None else "Analysis view."
        )

    def _set_batch_runs(self, runs, index):
        """Remember the fitted runs so the viewer can step through them."""
        self._batch_runs = list(runs)
        self._batch_index = max(0, min(index, len(self._batch_runs) - 1))
        self._update_batch_nav()

    def _clear_batch_runs(self):
        self._batch_runs = []
        self._batch_index = -1
        self._update_batch_nav()

    def _update_batch_nav(self):
        if not self._batch_runs:
            self.batch_nav.grid_remove()
            return
        task, _settings = self._batch_runs[self._batch_index]
        total = len(self._batch_runs)
        self.batch_pos_var.set(
            f"{self._batch_index + 1} of {total} · {task.sample} · {task.compound}"
        )
        self.batch_prev_button.configure(
            state="normal" if self._batch_index > 0 else "disabled"
        )
        self.batch_next_button.configure(
            state="normal" if self._batch_index < total - 1 else "disabled"
        )
        self.batch_nav.grid()

    def _batch_step(self, delta):
        """Show the previous (-1) or next (+1) fitted chromatogram."""
        if not self._batch_runs:
            return
        index = self._batch_index + delta
        if index < 0 or index >= len(self._batch_runs):
            return
        task, settings = self._batch_runs[index]
        self.load_batch_task(task, settings, runs=self._batch_runs, index=index)

    def load_batch_task(self, task, settings, runs=None, index=None, select_row=True):
        """
        Load one result into the chart and reproduce the method's fit.

        Returns True when the trace was loaded, False when it could not be.
        """
        self.set_status(f"Loading {task.sample} · {task.compound}…")
        self._load_mzml(str(task.path), task.sample, trace_index=task.trace_index)
        if self.time is None:
            return False
        if runs is not None:
            # a plain task list (an old caller) shares one settings object;
            # method results carry their own window per analyte
            normalised = []
            for entry in runs:
                if isinstance(entry, tuple):
                    normalised.append((entry[0], entry[1]))
                else:
                    normalised.append((entry, settings))
            self._set_batch_runs(normalised, index or 0)

        key = self._quant_peak_key(
            task.path, task.trace_index, task.compound
        )
        if runs is not None:
            # the row's chromatogram is now the one on screen, even if the
            # method's default thresholds find no peak.  Manual tuning can
            # then be saved with Use Peak without asking to load the row again.
            self._quant_loaded_key = (
                task.path, int(task.trace_index), str(task.compound)
            )
        snapshot = self._quant_peak_snapshots.get(key)
        if snapshot is not None:
            if self._restore_chart_peak(snapshot, select_row=select_row):
                return True
            # the trace changed, so the stored fit no longer applies
            self._quant_peak_snapshots.pop(key, None)

        if settings is not None:
            self.start_var.set(
                f"{settings.start:g}" if settings.start is not None
                else f"{self.time.min():.2f}"
            )
            self.end_var.set(
                f"{settings.end:g}" if settings.end is not None
                else f"{self.time.max():.2f}"
            )
            self.smooth_var.set(
                "auto" if settings.smoothing is None else str(settings.smoothing)
            )
            self.lambda_var.set(f"{settings.lamba:g}")
        else:
            self.start_var.set(f"{self.time.min():.2f}")
            self.end_var.set(f"{self.time.max():.2f}")

        self.update_window()
        if self.denoised is None:
            return False

        if settings is not None:
            self.prom_var.set(f"{settings.prominence_percent:g}")
            self.height_var.set(f"{settings.height_percent:g}")
            # Identify peaks applies the one-peak option, so set it first
            self.single_peak_var.set(1 if settings.single_peak else 0)
        self.identify_peaks()
        if self.peak_times is None:
            return False

        if settings is not None:
            for key in (
                "variation", "sigma_min", "sigma_max", "sigma_center",
                "gamma_min", "gamma_max", "gamma_center",
            ):
                value = getattr(settings, key, None)
                if value is not None:
                    self.fit_vars[key].set(f"{value:g}")
            self.fronted_var.set(-1 if settings.fronted else 1)
        self.fit_peaks()
        self._sync_quant_row(select=select_row)
        return True

    def _sync_quant_row(self, select=True):
        """Keep the result grid and the row shown in the chart in step."""
        if not self._quant_mode or not self._quant_results:
            return
        index = self._batch_index
        if index < 0 or index >= len(self._quant_results):
            return
        row = self._quant_results[index]
        self._quant_loaded_key = (row.path, row.channel_index, row.analyte)
        items = self.quant_tree.get_children()
        if not select or index >= len(items):
            return
        if self.quant_tree.selection() and self.quant_tree.index(
            self.quant_tree.selection()[0]
        ) == index:
            return
        self._quant_syncing = True
        try:
            self.quant_tree.selection_set(items[index])
            self.quant_tree.focus(items[index])
            self.quant_tree.see(items[index])
        finally:
            self._quant_syncing = False

    # ---------------------------------------------------- quantitation results
    @staticmethod
    def _quant_row_type(row):
        return {
            quantitation.ROLE_STANDARD: "Standard",
            quantitation.ROLE_QC: "QC",
        }.get(row.role, "Unknown")

    def _row_flags(self, row):
        parts = []
        if not row.found:
            parts.append("Not Found")
        if row.status not in ("ok", "not found"):
            parts.append(
                f"{row.status}: {row.message}" if row.message else row.status
            )
        return " · ".join(parts)

    def _format_area(self, value, digits=6):
        """
        Area text in base units.

        The scientific-notation option only changes how the number is written;
        it never rescales the value, so no K/M prefix is introduced.
        """
        if value is None:
            return ""
        if self.sci_area_var.get():
            return f"{value:.{max(2, digits - 1)}e}"
        return f"{value:.{digits}g}"

    def _apply_area_notation(self):
        """Redraw area values after the scientific-notation option changes."""
        if self._quant_results:
            self._refresh_quant_table()
        # the single-trace table is hidden while the Results Table owns the
        # window; re-filling it there would bring it back into the layout
        if self.areas and not self._quant_mode:
            total = sum(peak[4] for peak in self.areas)
            percents = [
                (peak[4] / total * 100.0) if total else 0.0
                for peak in self.areas
            ]
            self._fill_results(self.peak_tops, self.areas, percents)

    @staticmethod
    def _format_sn(value):
        return "" if value is None else f"{value:.3g}"

    def _quant_row_values(self, row):
        concentration = "—" if row.concentration is None else f"{row.concentration:.4g}"
        return (
            row.sample,
            self._quant_row_type(row),
            row.level,
            row.analyte,
            "" if row.rt is None else f"{row.rt:.3f}",
            self._format_area(row.area),
            self._format_sn(row.sn),
            "" if row.is_rt is None else f"{row.is_rt:.3f}",
            self._format_area(row.is_area),
            "" if row.ratio is None else f"{row.ratio:.5g}",
            concentration,
            "Yes" if row.used else "No",
            self._row_flags(row),
        )

    def _review_row_values(self, row):
        concentration = "—" if row.concentration is None else f"{row.concentration:.4g}"
        return (
            row.sample,
            self._quant_row_type(row),
            row.level,
            "" if row.rt is None else f"{row.rt:.3f}",
            self._format_area(row.area),
            self._format_sn(row.sn),
            "" if row.is_rt is None else f"{row.is_rt:.3f}",
            self._format_area(row.is_area),
            "" if row.ratio is None else f"{row.ratio:.5g}",
            concentration,
            "Yes" if row.used else "No",
            self._row_flags(row),
        )

    def _quant_summary(self):
        """
        Curve status for the Results Table header, kept to a count.

        Listing every analyte's equation, r² and n made the header grow into
        several lines as soon as a method had more than one component.  The
        full curve - and its equation - belongs to the Calibration Curve view,
        which shows one component at a time.
        """
        count = len(self._quant_fits)
        if count == 0:
            return "no calibration curve"
        if count == 1:
            return "1 calibration curve"
        return f"{count} calibration curves"

    def _set_quant_buttons(self, enabled):
        state = "normal" if enabled and not self._quant_running else "disabled"
        for button in (
            self.quant_update_button, self.quant_export_button,
            self.exclude_button, self.include_button,
            self.review_use_button, self.not_found_button,
            self.update_component_button, self.revert_button,
            self.calibration_exclude_button, self.calibration_include_button,
        ):
            button.configure(state=state)
        nav = "normal" if enabled and not self._quant_running else "disabled"
        self.review_prev_button.configure(state=nav)
        self.review_next_button.configure(state=nav)
        if self._quant_running:
            self.calibration_fit_combo.configure(state="disabled")
            self.calibration_weight_combo.configure(state="disabled")
            self.calibration_default_button.configure(state="disabled")
            self.calibration_apply_button.configure(state="disabled")
            self.calibration_save_button.configure(state="disabled")
        else:
            self._sync_calibration_curve_controls()
        self._on_calibration_select()

    def set_quant_hint(self, text):
        self.quant_hint_var.set(text)

    def _cancel_quant_load(self):
        """Drop a result selection that has not been loaded into the chart yet."""
        if self._quant_load_job is None:
            return
        try:
            self.root.after_cancel(self._quant_load_job)
        except tk.TclError:
            pass
        self._quant_load_job = None

    def clear_quant_results(self, message="File > New Results Table… builds the table."):
        self._cancel_quant_load()
        self._quant_results = []
        self._quant_fits = {}
        self._quant_peak_snapshots.clear()
        self._quant_loaded_key = None
        for tree in (
            self.quant_tree, self.review_tree,
            self.calibration_tree, self.statistics_tree,
        ):
            tree.delete(*tree.get_children())
        self.review_combo.delete(0, "end")
        self.calibration_combo.configure(values=[])
        self.calibration_combo.set("")
        self._review_indices = []
        self._calibration_rows = []
        if hasattr(self, "review_combo"):
            self._refresh_review_combo()
            self._refresh_calibration_combo()
        self.quant_hint_var.set(message)
        self._set_quant_buttons(False)
        self._clear_batch_runs()
        self._chart_is_calibration = False

    def add_quant_result(self, row):
        self._quant_results.append(row)
        item = self.quant_tree.insert("", "end", values=self._quant_row_values(row))
        self.quant_tree.see(item)
        self.quant_hint_var.set(
            f"Running… {len(self._quant_results)} row(s) collected."
        )

    def apply_quant_calibration(self, rows, fits):
        self._quant_results = list(rows)
        self._quant_fits = dict(fits)
        self._refresh_quant_views()
        self._set_quant_buttons(bool(rows))
        self.quant_hint_var.set(
            f"{len(rows)} row(s) · {self._quant_summary()}"
        )

    def _refresh_quant_table(self, select_index=None):
        """Refresh every view; kept as the name the rest of the window calls."""
        self._refresh_quant_views(select_index)

    def _refresh_quant_views(self, select_index=None):
        self._refresh_results_tree(select_index)
        self._refresh_review_combo()
        self._refresh_review_tree()
        self._refresh_calibration_combo()
        self._refresh_calibration_tree()
        self._refresh_statistics()
        if self._quant_view == "calibration":
            self._redraw_calibration()

    def _refresh_results_tree(self, select_index=None):
        if select_index is None:
            selection = self.quant_tree.selection()
            select_index = self.quant_tree.index(selection[0]) if selection else -1
        self._quant_syncing = True
        try:
            self.quant_tree.delete(*self.quant_tree.get_children())
            for row in self._quant_results:
                self.quant_tree.insert("", "end", values=self._quant_row_values(row))
            items = self.quant_tree.get_children()
            if 0 <= select_index < len(items):
                self.quant_tree.selection_set(items[select_index])
                self.quant_tree.focus(items[select_index])
                self.quant_tree.see(items[select_index])
        finally:
            self._quant_syncing = False

    # ---------------------------------------------------------- multi-view
    def _on_quant_tab(self, event=None):
        try:
            index = self.quant_tabs.index(self.quant_tabs.select())
        except tk.TclError:
            return
        view = ("results", "review", "calibration", "statistics")[index]
        self._quant_view = view
        if view == "calibration":
            self._refresh_calibration_combo()
            self._refresh_calibration_tree()
            self._redraw_calibration()
            return
        self._show_chromatogram_chart()
        if view == "review":
            self._refresh_review_combo()
            self._refresh_review_tree()
        elif view == "statistics":
            self._refresh_statistics()

    def show_quant_view(self, name="results"):
        """View > Results Table / Peak Review / Calibration Curve / Statistics."""
        order = {"results": 0, "review": 1, "calibration": 2, "statistics": 3}
        if not self._quant_mode:
            self.open_method()
        if not self._quant_mode:
            return
        index = order.get(name, 0)
        try:
            self.quant_tabs.select(index)
        except tk.TclError:
            return
        self._on_quant_tab()

    def _show_analysis_figure(self, figure, name="chart"):
        """Draw an analysis figure and remember it is not a calibration chart."""
        self._chart_is_calibration = False
        self._chromatogram_figure = figure
        self.chart.show(figure, name=name)

    def _show_chromatogram_chart(self):
        """Leave the calibration view: put the chromatogram back on screen."""
        if not self._chart_is_calibration:
            return
        self._chart_is_calibration = False
        if self._chromatogram_figure is not None:
            self.chart.show(self._chromatogram_figure, name="chromatogram")
        else:
            self.chart.show_message(
                "No chromatogram",
                "Select a result row or open a sample to see its chromatogram.",
            )

    # ------------------------------------------------------------ peak review
    def _refresh_review_combo(self):
        method = getattr(self._method_dock, "method", None)
        names = [analyte.name for analyte in method.analytes] if method else []
        current = self._review_component
        self.review_combo.delete(0, "end")
        for name in names:
            self.review_combo.insert("end", name)
        if not names:
            self._review_component = ""
            return
        if current not in names:
            current = names[0]
        self._review_component = current
        index = names.index(current)
        self.review_combo.selection_clear(0, "end")
        self.review_combo.selection_set(index)
        self.review_combo.see(index)

    def _on_review_component(self, event=None):
        selection = self.review_combo.curselection()
        if not selection:
            return
        self._review_component = self.review_combo.get(selection[0])
        self._refresh_review_tree()

    def _refresh_review_tree(self):
        if not hasattr(self, "review_tree"):
            return
        previous = self._review_result_index()
        records = [
            (index, row)
            for index, row in enumerate(self._quant_results)
            if row.analyte == self._review_component
        ]
        self._review_syncing = True
        try:
            self.review_tree.delete(*self.review_tree.get_children())
            self._review_indices = [index for index, _row in records]
            for _index, row in records:
                self.review_tree.insert(
                    "", "end", values=self._review_row_values(row)
                )
            items = self.review_tree.get_children()
            if items:
                # keep the row the reviewer was on when the table is rebuilt
                position = (
                    self._review_indices.index(previous)
                    if previous in self._review_indices else 0
                )
                item = items[position]
                self.review_tree.selection_set(item)
                self.review_tree.focus(item)
                self.review_tree.see(item)
        finally:
            self._review_syncing = False

    def _review_result_index(self):
        selection = self.review_tree.selection()
        if not selection:
            return None
        position = self.review_tree.index(selection[0])
        if 0 <= position < len(self._review_indices):
            return self._review_indices[position]
        return None

    def _on_review_select(self, event=None):
        if self._review_syncing or self._quant_running:
            return
        index = self._review_result_index()
        if index is None:
            return
        row = self._quant_results[index]
        key = (row.path, row.channel_index, row.analyte)
        if self._batch_index == index and self._quant_loaded_key == key:
            return
        self._cancel_quant_load()
        self._quant_load_job = self.root.after(
            60, lambda: self._load_quant_index(index, select_row=False)
        )

    def _review_step(self, delta):
        selection = self.review_tree.selection()
        if not selection:
            items = self.review_tree.get_children()
            if items:
                self.review_tree.selection_set(items[0])
                self._on_review_select()
            return
        position = self.review_tree.index(selection[0]) + delta
        items = self.review_tree.get_children()
        if not (0 <= position < len(items)):
            return
        self._review_syncing = True
        try:
            self.review_tree.selection_set(items[position])
            self.review_tree.focus(items[position])
            self.review_tree.see(items[position])
        finally:
            self._review_syncing = False
        index = self._review_result_index()
        if index is not None:
            self._load_quant_index(index, select_row=False)

    def set_peak_not_found(self):
        index = self._review_result_index()
        if index is None:
            return
        row = self._quant_results[index]
        row.found = False
        row.area = None
        row.sn = None
        row.ratio = None
        row.is_area = None
        row.is_rt = None
        row.concentration = None
        row.status = "not found"
        row.message = "Set to 'Not Found' in Peak Review."
        self._quant_peak_snapshots.pop(
            self._quant_peak_key(row.path, row.channel_index, row.analyte),
            None,
        )
        self._quant_fits = quantitation.apply_calibration(
            self._quant_results, self._method_dock.method
        )
        self._refresh_quant_views()
        self.quant_hint_var.set(
            f"{len(self._quant_results)} row(s) · {self._quant_summary()}"
        )
        self.set_status(f"{row.sample} · {row.analyte}: peak marked as not found.")

    def revert_peak(self):
        index = self._review_result_index()
        if index is None:
            return
        self._remeasure_row(index, "Reverted to the method's integration.")

    def _remeasure_row(self, index, note):
        row = self._quant_results[index]
        method = getattr(self._method_dock, "method", None)
        if method is None:
            return
        analyte = method.analyte_named(row.analyte)
        if analyte is None:
            return
        try:
            traces = self._read_mzml_cached(Path(row.path))
        except Exception as err:
            messagebox.showerror(
                "Cannot read the sample", str(err), parent=self.root
            )
            return
        sample = quantitation.MethodSample(
            path=Path(row.path), role=row.role, level=row.level
        )
        try:
            fresh = quantitation.measure_analyte(
                sample, method, analyte, traces
            )
        except Exception as err:
            messagebox.showerror("Cannot integrate", str(err), parent=self.root)
            return
        row.rt = fresh.rt
        row.area = fresh.area
        row.sn = fresh.sn
        row.is_label = fresh.is_label
        row.is_rt = fresh.is_rt
        row.is_area = fresh.is_area
        row.ratio = fresh.ratio
        row.status = fresh.status
        row.message = fresh.message
        row.found = fresh.area is not None
        # this row now follows the method again
        self._quant_peak_snapshots.pop(
            self._quant_peak_key(row.path, row.channel_index, row.analyte),
            None,
        )
        self._quant_fits = quantitation.apply_calibration(
            self._quant_results, method
        )
        self._refresh_quant_views()
        self.quant_hint_var.set(
            f"{len(self._quant_results)} row(s) · {self._quant_summary()}"
        )
        self.set_status(f"{row.sample} · {row.analyte}: {note}")

    # --------------------------------------------------------- calibration
    def _calibration_points(self, analyte_name):
        method = getattr(self._method_dock, "method", None)
        points = []
        rows = []
        if method is None:
            return points, rows
        for index, row in enumerate(self._quant_results):
            if row.analyte != analyte_name or row.ratio is None:
                continue
            if row.role not in (
                quantitation.ROLE_STANDARD, quantitation.ROLE_QC
            ):
                continue
            level = method.level_named(row.level)
            if level is None:
                continue
            points.append({
                "concentration": level.concentration,
                "response": row.ratio,
                "role": "standard" if row.role == quantitation.ROLE_STANDARD else "qc",
                "sample": row.sample,
                "used": row.used,
            })
            rows.append(index)
        return points, rows

    def _refresh_calibration_combo(self):
        method = getattr(self._method_dock, "method", None)
        names = [analyte.name for analyte in method.analytes] if method else []
        current = self.calibration_combo.get()
        self.calibration_combo.configure(values=names)
        if not names:
            self._calibration_component = ""
            self.calibration_combo.set("")
            if hasattr(self, "calibration_fit_combo"):
                self._sync_calibration_curve_controls()
            return
        if self._calibration_component not in names:
            self._calibration_component = (
                current if current in names
                else (self._review_component if self._review_component in names else names[0])
            )
        self.calibration_combo.set(self._calibration_component)
        if hasattr(self, "calibration_fit_combo"):
            self._sync_calibration_curve_controls(self._calibration_component)

    def _on_calibration_component(self, event=None):
        self._calibration_component = self.calibration_combo.get()
        self._sync_calibration_curve_controls(self._calibration_component)
        self._refresh_calibration_tree()
        self._redraw_calibration()

    def _sync_calibration_curve_controls(self, name=None):
        """Show the selected component's own (or the method's) Fit/Weighting."""
        method = getattr(self._method_dock, "method", None)
        name = name or self._calibration_component or self.calibration_combo.get()
        analyte = method.analyte_named(name) if method and name else None
        if analyte is None:
            self.calibration_fit_combo.set("")
            self.calibration_weight_combo.set("")
            self.calibration_fit_combo.configure(state="disabled")
            self.calibration_weight_combo.configure(state="disabled")
            self.calibration_default_button.configure(state="disabled")
            self.calibration_apply_button.configure(state="disabled")
            self.calibration_save_button.configure(state="disabled")
            return
        settings = quantitation.analyte_calibration(analyte, method)
        self.calibration_fit_combo.configure(state="readonly")
        self.calibration_weight_combo.configure(state="readonly")
        mode = (
            quantitation.CURVE_MODES.index(settings.mode)
            if settings.mode in quantitation.CURVE_MODES else 0
        )
        weight = (
            quantitation.WEIGHTS.index(settings.weight)
            if settings.weight in quantitation.WEIGHTS else 0
        )
        self.calibration_fit_combo.current(mode)
        self.calibration_weight_combo.current(weight)
        self.calibration_default_button.configure(
            state="normal" if analyte.calibration is not None else "disabled"
        )
        action = "disabled" if self._quant_running else "normal"
        self.calibration_apply_button.configure(state=action)
        self.calibration_save_button.configure(state=action)

    def _on_calibration_curve_changed(self, event=None):
        """Apply Fit/Weighting to the selected component and refit its curve."""
        name = self._calibration_component or self.calibration_combo.get()
        method = getattr(self._method_dock, "method", None)
        analyte = method.analyte_named(name) if method and name else None
        if analyte is None:
            return
        mode = quantitation.CURVE_MODES[max(0, self.calibration_fit_combo.current())]
        weight = quantitation.WEIGHTS[max(0, self.calibration_weight_combo.current())]
        analyte.calibration = quantitation.Calibration(mode=mode, weight=weight)
        self._recalculate_calibration(name)
        self.calibration_default_button.configure(state="normal")
        self.set_status(
            f"{name}: Fit = {quantitation.CURVE_LABELS.get(mode, mode)}, "
            f"Weighting = {quantitation.WEIGHT_LABELS.get(weight, weight)} "
            "— every sample's concentration was recalculated; use "
            "Save method… to keep this setting."
        )

    def _use_method_calibration(self):
        """Drop the selected component's override and refit it."""
        name = self._calibration_component or self.calibration_combo.get()
        method = getattr(self._method_dock, "method", None)
        analyte = method.analyte_named(name) if method and name else None
        if analyte is None:
            return
        analyte.calibration = None
        self._sync_calibration_curve_controls(name)
        self._recalculate_calibration(name)
        self.set_status(
            f"{name}: using the method-wide Fit and Weighting; every sample's "
            "concentration was recalculated."
        )

    def _apply_calibration_settings(self):
        """Refit the selected component across every sample right now."""
        name = self._calibration_component or self.calibration_combo.get()
        if not name or self._method_dock is None:
            return
        self._recalculate_calibration(name)
        self.set_status(
            f"{name}: applied to {len(self._quant_results)} sample row(s); "
            "concentrations recalculated."
        )

    def _save_calibration_method(self):
        """Save the method, including each component's Fit/Weighting."""
        if self._method_dock is None:
            return
        if self._method_dock._save_method():
            self.set_status(
                "Method saved with the calibration settings of every component."
            )

    def _recalculate_calibration(self, name):
        """Refit after a per-component Fit/Weighting change; no re-integration."""
        method = getattr(self._method_dock, "method", None)
        if method is None:
            return
        self._quant_fits = quantitation.apply_calibration(
            self._quant_results, method
        )
        self._refresh_quant_views()
        self._set_quant_buttons(bool(self._quant_results))
        self.quant_hint_var.set(
            f"{len(self._quant_results)} row(s) · {self._quant_summary()}"
        )

    def _refresh_calibration_tree(self):
        if not hasattr(self, "calibration_tree"):
            return
        previous = self._calibration_result_index()
        name = self._calibration_component or self.calibration_combo.get()
        points, rows = self._calibration_points(name)
        self._calibration_rows = rows
        self.calibration_tree.delete(*self.calibration_tree.get_children())
        for index, _row in zip(rows, points):
            row = self._quant_results[index]
            nominal_value = _row["concentration"]
            nominal = "—" if nominal_value is None else f"{nominal_value:g}"
            calculated = row.concentration
            if (
                nominal_value is not None and nominal_value != 0
                and calculated is not None and np.isfinite(calculated)
            ):
                relative_error = (
                    (calculated - nominal_value) / nominal_value * 100.0
                )
                relative_error = f"{relative_error:.2f}"
            else:
                relative_error = "—"
            self.calibration_tree.insert(
                "", "end",
                values=(
                    row.sample,
                    self._quant_row_type(row),
                    row.level,
                    nominal,
                    f"{_row['response']:.5g}",
                    "—" if calculated is None else f"{calculated:.4g}",
                    relative_error,
                    "Yes" if row.used else "No",
                ),
            )
        items = self.calibration_tree.get_children()
        if items and previous is not None and previous in rows:
            item = items[rows.index(previous)]
            self.calibration_tree.selection_set(item)
            self.calibration_tree.focus(item)
            self.calibration_tree.see(item)

    def _redraw_calibration(self):
        name = self._calibration_component or self.calibration_combo.get()
        if not name:
            return
        method = getattr(self._method_dock, "method", None)
        if method is None:
            return
        fit = self._quant_fits.get(name)
        points, _rows = self._calibration_points(name)
        figure = calibration_figure(
            points, fit,
            f"Calibration — {name}",
            method.unit,
            show_qcs=bool(self._show_qcs.get()),
            show_legend=bool(self._show_legend.get()),
        )
        if not self._chart_is_calibration:
            self._chromatogram_figure = self.chart.last_figure
            self._chart_is_calibration = True
        self.chart.show(figure, name=f"Calibration {name}")

    def _on_calibration_select(self, event=None):
        """Exclude/Include act on the selected calibration point."""
        state = (
            "normal"
            if self.calibration_tree.selection() and not self._quant_running
            else "disabled"
        )
        self.calibration_exclude_button.configure(state=state)
        self.calibration_include_button.configure(state=state)

    def _calibration_result_index(self):
        selection = self.calibration_tree.selection()
        if not selection:
            return None
        position = self.calibration_tree.index(selection[0])
        if 0 <= position < len(self._calibration_rows):
            return self._calibration_rows[position]
        return None

    def set_calibration_used(self, used):
        index = self._calibration_result_index()
        if index is None:
            return
        self._set_row_used(index, used)

    def set_row_used(self, used):
        index = self._current_result_index()
        if index is None:
            return
        self._set_row_used(index, used)

    def _current_result_index(self):
        if self._quant_view == "review":
            return self._review_result_index()
        if self._quant_view == "calibration":
            return self._calibration_result_index()
        selection = self.quant_tree.selection()
        if not selection:
            return None
        return self.quant_tree.index(selection[0])

    def _set_row_used(self, index, used):
        if not (0 <= index < len(self._quant_results)):
            return
        row = self._quant_results[index]
        if row.role != quantitation.ROLE_STANDARD:
            self.set_status("Only standard points take part in the curve.")
            return
        row.used = bool(used)
        method = getattr(self._method_dock, "method", None)
        if method is not None:
            self._quant_fits = quantitation.apply_calibration(
                self._quant_results, method
            )
        self._refresh_quant_views()
        self.quant_hint_var.set(
            f"{len(self._quant_results)} row(s) · {self._quant_summary()}"
        )
        self.set_status(
            f"{row.sample} · {row.analyte}: "
            f"{'included in' if used else 'excluded from'} the curve."
        )

    # ---------------------------------------------------------- statistics
    def _refresh_statistics(self):
        if not hasattr(self, "statistics_tree"):
            return
        method = getattr(self._method_dock, "method", None)
        self.statistics_tree.delete(*self.statistics_tree.get_children())
        if method is None or not self._quant_results:
            return
        grouping = next(
            (key for key, label in quantitation.STAT_GROUPINGS.items()
             if label == self.stat_grouping_combo.get()),
            "level",
        )
        metric = next(
            (key for key, label in quantitation.STAT_METRICS.items()
             if label == self.stat_metric_combo.get()),
            "concentration",
        )
        table = quantitation.statistics(
            self._quant_results, method, metric=metric, grouping=grouping
        )

        def number(value, digits=5):
            # the area metric follows the scientific-notation option too
            if metric == "area":
                return self._format_area(value, digits)
            return "" if value is None else f"{value:.{digits}g}"

        for analyte in method.analytes:
            for stat in table.get(analyte.name, []):
                self.statistics_tree.insert(
                    "", "end",
                    values=(
                        analyte.name,
                        stat.group,
                        stat.n,
                        number(stat.mean, 5),
                        number(stat.sd, 4),
                        "" if stat.cv is None else f"{stat.cv:.2f}",
                        "" if stat.nominal is None else f"{stat.nominal:g}",
                        "" if stat.accuracy is None else f"{stat.accuracy:.2f}",
                    ),
                )

    def set_quant_running(self, running):
        self._quant_running = bool(running)
        self._set_quant_buttons(bool(self._quant_results))

    def finish_quant_run(self, cancelled=False):
        """Called by the dock when its worker ends; picks the first result."""
        self._quant_running = False
        self._set_quant_buttons(bool(self._quant_results))
        if cancelled:
            self.quant_hint_var.set(
                f"Stopped after {len(self._quant_results)} row(s)."
            )
            return
        if not self._quant_results:
            self.quant_hint_var.set("No quantitation rows were produced.")
            return
        fitted = sum(1 for row in self._quant_results if row.status == "ok")
        self.quant_hint_var.set(
            f"{len(self._quant_results)} row(s), {fitted} quantified · "
            f"{self._quant_summary()}"
        )
        self.set_status(
            f"Results Table created: {len(self._quant_results)} row(s), "
            f"{fitted} quantified. Select a result to review its peak."
        )
        if self._quant_mode:
            try:
                self.quant_tabs.select(0)
            except tk.TclError:
                pass
            self._quant_view = "results"
            self._select_quant_row(0)

    def _select_quant_row(self, index):
        if not self._quant_mode:
            return
        items = self.quant_tree.get_children()
        if not (0 <= index < len(items)):
            return
        self._quant_syncing = True
        try:
            self.quant_tree.selection_set(items[index])
            self.quant_tree.focus(items[index])
            self.quant_tree.see(items[index])
        finally:
            self._quant_syncing = False
        if self._quant_load_job is not None:
            try:
                self.root.after_cancel(self._quant_load_job)
            except tk.TclError:
                pass
        self._quant_load_job = self.root.after(
            10, lambda: self._load_quant_index(index, select_row=False)
        )

    def _on_quant_select(self, event=None):
        if self._quant_syncing or self._quant_running:
            return
        selection = self.quant_tree.selection()
        if not selection:
            return
        index = self.quant_tree.index(selection[0])
        if not (0 <= index < len(self._quant_results)):
            return
        row = self._quant_results[index]
        key = (row.path, row.channel_index, row.analyte)
        if self._batch_index == index and self._quant_loaded_key == key:
            return
        if self._quant_load_job is not None:
            try:
                self.root.after_cancel(self._quant_load_job)
            except tk.TclError:
                pass
        self._quant_load_job = self.root.after(
            80, lambda: self._load_quant_index(index, select_row=False)
        )

    def _load_quant_selected(self):
        if self._quant_running:
            return
        selection = self.quant_tree.selection()
        if not selection:
            return
        self._load_quant_index(
            self.quant_tree.index(selection[0]), select_row=False
        )

    def _load_quant_index(self, index, select_row=False):
        self._quant_load_job = None
        self._chart_is_calibration = False
        if not (0 <= index < len(self._quant_results)):
            return
        row = self._quant_results[index]
        key = (row.path, row.channel_index, row.analyte)
        if self._batch_index == index and self._quant_loaded_key == key:
            # already on screen; do not re-read the file for a no-op selection
            if select_row:
                self._sync_quant_row(select=True)
            return
        if self._quant_running:
            return
        runs = self._quant_runs_from_results()
        if index >= len(runs):
            return
        task, settings = runs[index]
        self.load_batch_task(
            task, settings, runs=runs, index=index, select_row=select_row
        )

    def _quant_runs_from_results(self):
        method = getattr(self._method_dock, "method", None)
        if method is None:
            return []
        runs = []
        for row in self._quant_results:
            analyte = method.analyte_named(row.analyte)
            task = batch.BatchTask(
                path=row.path,
                trace_index=row.channel_index,
                trace_label=row.channel_label,
                sample=row.sample,
                compound=row.analyte,
            )
            settings = (
                quantitation.analyte_settings(analyte, method)
                if analyte is not None else method.settings
            )
            runs.append((task, settings))
        return runs

    def use_selected_peak(self):
        """Write the peaks fitted in the chart into the selected row."""
        index = self._current_result_index()
        if index is None:
            return
        self._update_row_from_chart(index)

    @staticmethod
    def _quant_peak_key(path, channel_index, analyte) -> tuple:
        """Identity of one result row, usable while a batch is being reviewed."""
        return (str(Path(path)), int(channel_index), str(analyte))

    def _capture_chart_peak(self) -> dict | None:
        """Take a self-contained copy of the fit currently shown in the chart."""
        if (
            self.time is None or self.x is None or self.y is None
            or not self.areas
        ):
            return None
        return {
            # cheap identity check: a changed source file must fall back to a
            # fresh integration instead of restoring a stale fit
            "time_len": int(self.time.size),
            "time_first": float(self.time[0]),
            "time_last": float(self.time[-1]),
            "x": np.array(self.x, dtype=float, copy=True),
            "y": np.array(self.y, dtype=float, copy=True),
            "denoised": (
                None if self.denoised is None
                else np.array(self.denoised, dtype=float, copy=True)
            ),
            "areas": [
                tuple(float(value) for value in peak) for peak in self.areas
            ],
            "peak_tops": [
                (float(rt), float(height)) for rt, height in self.peak_tops
            ],
            "peak_times": (
                None if self.peak_times is None
                else np.array(self.peak_times, dtype=float, copy=True)
            ),
            "peak_heights": (
                None if self.peak_heights is None
                else np.array(self.peak_heights, dtype=float, copy=True)
            ),
            "fit_sigma_unit": self._fit_sigma_unit,
            "start": self.start,
            "end": self.end,
            "start_text": self.start_var.get(),
            "end_text": self.end_var.get(),
            "smooth_text": self.smooth_var.get(),
            "lambda_text": self.lambda_var.get(),
            "prom_text": self.prom_var.get(),
            "height_text": self.height_var.get(),
            "fit_text": {
                key: variable.get() for key, variable in self.fit_vars.items()
            },
            "fronted": self.fronted_var.get(),
            "single_peak": self.single_peak_var.get(),
        }

    def _restore_chart_peak(self, snapshot: dict, select_row=True) -> bool:
        """
        Put a peak saved by Use Peak back in the chart without fitting again.

        The stored fit is used only while the trace still has the same shape;
        otherwise the caller falls back to the method's integration.
        """
        if self.time is None:
            return False
        try:
            if int(snapshot["time_len"]) != int(self.time.size):
                return False
            if not (
                np.isclose(float(snapshot["time_first"]), float(self.time[0]))
                and np.isclose(float(snapshot["time_last"]), float(self.time[-1]))
            ):
                return False
            self.start = snapshot["start"]
            self.end = snapshot["end"]
            self.x = np.array(snapshot["x"], dtype=float, copy=True)
            self.y = np.array(snapshot["y"], dtype=float, copy=True)
            denoised = snapshot["denoised"]
            self.denoised = (
                None if denoised is None
                else np.array(denoised, dtype=float, copy=True)
            )
            self.areas = [
                tuple(float(value) for value in peak)
                for peak in snapshot["areas"]
            ]
            self.peak_tops = [
                (float(rt), float(height))
                for rt, height in snapshot["peak_tops"]
            ]
            peak_times = snapshot["peak_times"]
            self.peak_times = (
                None if peak_times is None
                else np.array(peak_times, dtype=float, copy=True)
            )
            peak_heights = snapshot["peak_heights"]
            self.peak_heights = (
                None if peak_heights is None
                else np.array(peak_heights, dtype=float, copy=True)
            )
            self._fit_sigma_unit = snapshot["fit_sigma_unit"]
            self._update_fit_hint()
            self.start_var.set(snapshot["start_text"])
            self.end_var.set(snapshot["end_text"])
            self.smooth_var.set(snapshot["smooth_text"])
            self.lambda_var.set(snapshot["lambda_text"])
            self.prom_var.set(snapshot["prom_text"])
            self.height_var.set(snapshot["height_text"])
            for key, text in snapshot["fit_text"].items():
                if key in self.fit_vars:
                    self.fit_vars[key].set(text)
            self.fronted_var.set(snapshot["fronted"])
            # older snapshots were made before the one-peak option existed
            self.single_peak_var.set(int(snapshot.get("single_peak", 0)))
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            return False

        total_area = sum(peak[4] for peak in self.areas)
        percents = [
            (peak[4] / total_area * 100) if total_area else 0.0
            for peak in self.areas
        ]
        subtitle = (
            f"{len(self.areas)} peaks · saved with Use Peak · "
            f"total area {total_area:.4g}"
        )
        self._show_analysis_figure(
            fit_figure(
                self.x, self.y, self.denoised, self.areas,
                self.sample_name, subtitle,
                show_labels=bool(self.label_centres.get()),
            )
        )
        self._fill_results(self.peak_tops, self.areas, percents)
        self._refresh_state()
        self._sync_quant_row(select=select_row)
        self.set_status(
            f"{self.sample_name}: restored the peak saved with Use Peak."
        )
        return True

    def _choose_chart_peak(self, usable):
        """
        Which fitted peak Use Peak should store, or None when cancelled.

        A window can hold several fitted peaks - the analyte plus a neighbour
        or an impurity - and only one of them belongs to the result row.  The
        choice is offered in the order of the Fitted peaks table, with the
        peak holding the largest share of the total area preselected (which
        is the one Use Peak used to take silently).  A chart with a single
        usable peak needs no dialog.
        """
        if len(usable) == 1:
            return usable[0]
        total = sum(float(peak[4]) for peak in self.areas)
        largest = max(usable, key=lambda i: float(self.areas[i][4]))
        labels = []
        for i in usable:
            area = float(self.areas[i][4])
            share = (area / total * 100.0) if total else 0.0
            labels.append(
                f"Peak {i + 1} · RT {self.peak_tops[i][0]:.3f} min · "
                f"area {self._format_area(area)} · {share:.2f} % of total area"
            )
        index = choose_from_list(
            labels, self.root,
            title="Use a fitted peak",
            heading=f"{len(usable)} fitted peaks in the chart",
            prompt=(
                "Pick the peak to store in the selected row. The peak with "
                "the largest share of the total area is preselected."
            ),
            preselect=usable.index(largest),
            confirm_label="Use peak",
        )
        return None if index is None else usable[index]

    def _update_row_from_chart(self, index):
        if self._quant_running:
            return
        if not (0 <= index < len(self._quant_results)):
            return
        row = self._quant_results[index]
        method = getattr(self._method_dock, "method", None)
        if method is None:
            return
        if self._quant_loaded_key != (row.path, row.channel_index, row.analyte):
            messagebox.showinfo(
                "Load the row first",
                "Select the result row so its chromatogram is in the chart, "
                "then update it.",
                parent=self.root,
            )
            return
        if not self.areas:
            messagebox.showinfo(
                "No fitted peaks",
                "Fit the peaks in the chart first (Fit peaks), then use the peak.",
                parent=self.root,
            )
            return
        usable = [
            i for i, peak in enumerate(self.areas)
            if np.isfinite(float(peak[4])) and float(peak[4]) > 0
        ]
        if not usable:
            messagebox.showinfo(
                "No fitted peaks",
                "The fitted peaks have no positive area to use.",
                parent=self.root,
            )
            return
        best = self._choose_chart_peak(usable)
        if best is None:
            return
        area = float(self.areas[best][4])
        rt = float(self.peak_tops[best][0])

        analyte = method.analyte_named(row.analyte)
        ratio = area
        is_label = ""
        is_rt = is_area = None
        status, message = "ok", ""
        if analyte is not None and analyte.internal_standard is not None:
            is_label = analyte.internal_standard.label
            is_start, is_end = quantitation.internal_standard_window(analyte, method)
            try:
                traces = self._read_mzml_cached(Path(row.path))
                measurement = quantitation.measure_channel(
                    traces, Path(row.path), analyte.internal_standard,
                    is_start, is_end,
                    quantitation.analyte_settings(analyte, method),
                )
            except Exception as err:
                messagebox.showerror(
                    "Cannot measure the internal standard", str(err),
                    parent=self.root,
                )
                return
            is_rt, is_area = measurement.rt, measurement.area
            if is_area:
                ratio = area / is_area
            else:
                ratio = None
                status = "no IS"
                message = measurement.message or "No internal-standard peak."

        row.rt = rt
        row.area = area
        height = float(self.peak_tops[best][1])
        noise = peak_analysis.noise_level(self.denoised)
        row.sn = (
            height / noise if noise and height > 0 else None
        )
        row.is_label = is_label
        row.is_rt = is_rt
        row.is_area = is_area
        row.ratio = ratio
        row.status = status
        row.message = message
        row.found = True

        # keep the exact chart fit with the row: selecting this result again
        # restores it instead of running the method's integration a second time
        snapshot = self._capture_chart_peak()
        if snapshot is not None:
            self._quant_peak_snapshots[
                self._quant_peak_key(row.path, row.channel_index, row.analyte)
            ] = snapshot

        self._quant_fits = quantitation.apply_calibration(self._quant_results, method)
        self._refresh_quant_views(select_index=index)
        self._set_quant_buttons(True)
        self.quant_hint_var.set(
            f"{len(self._quant_results)} row(s) · {self._quant_summary()}"
        )
        self.set_status(
            f"Updated {row.sample} · {row.analyte} from the fitted peaks. "
            "This fit is saved for revisiting."
        )

    def update_component_method(self):
        """
        Apply the chart's integration settings to this component in every
        sample (MultiQuant: Update Quantitation Method for Component).
        """
        if self._quant_running:
            return
        index = self._review_result_index()
        if index is None:
            index = self._current_result_index()
        if index is None:
            messagebox.showinfo(
                "Select a peak",
                "Select a result of the component in Peak Review first.",
                parent=self.root,
            )
            return
        row = self._quant_results[index]
        if self._quant_loaded_key != (row.path, row.channel_index, row.analyte):
            messagebox.showinfo(
                "Load the peak first",
                "Select the result row so its chromatogram is in the chart, "
                "adjust the window and fit, then update the method.",
                parent=self.root,
            )
            return
        if not self.areas:
            messagebox.showinfo(
                "No fitted peaks",
                "Fit the peaks in the chart before updating the method.",
                parent=self.root,
            )
            return
        snapshot = self.chart_settings()
        if snapshot is None:
            return
        method = getattr(self._method_dock, "method", None)
        if method is None:
            return
        analyte = method.analyte_named(row.analyte)
        if analyte is None:
            return
        analyte_index = method.analytes.index(analyte)
        method.analytes[analyte_index] = replace(
            analyte,
            start=snapshot.start,
            end=snapshot.end,
            settings=snapshot,
        )
        self._review_component = row.analyte
        if not self._method_dock.rerun_component(row.analyte):
            self.set_status(
                "The component could not be re-integrated; try again after "
                "the current run finishes."
            )
            return
        self.set_status(
            f"Updating {row.analyte} in every sample with the settings on screen…"
        )
        self.quant_hint_var.set(f"Updating {row.analyte} in every sample…")

    def apply_component_rows(self, analyte_name: str, rows):
        """Replace one component's rows after a re-integration, then recalibrate."""
        method = getattr(self._method_dock, "method", None)
        if method is None:
            return
        # the re-integration returns every sample of the component, so the
        # component's old rows are replaced as a block where they stood
        old_used = {
            (str(row.path), row.analyte): row.used
            for row in self._quant_results
            if row.analyte == analyte_name
        }
        fresh = list(rows)
        for row in fresh:
            # an excluded standard stays excluded while its peak is updated
            row.used = old_used.get((str(row.path), row.analyte), row.used)
        # a component-wide re-integration supersedes any single-row corrections
        for key in [
            key for key in self._quant_peak_snapshots if key[2] == analyte_name
        ]:
            self._quant_peak_snapshots.pop(key, None)
        kept = []
        position = None
        for row in self._quant_results:
            if row.analyte == analyte_name:
                if position is None:
                    position = len(kept)
                continue
            kept.append(row)
        if position is None:
            position = len(kept)
        merged = kept[:position] + fresh + kept[position:]
        self._quant_results = merged
        self._quant_fits = quantitation.apply_calibration(merged, method)
        self._refresh_quant_views()
        self._set_quant_buttons(bool(merged))
        self.quant_hint_var.set(
            f"{len(merged)} row(s) · {self._quant_summary()}"
        )
        self.set_status(
            f"{analyte_name}: updated in {len(rows)} sample(s) and the curve recalculated."
        )

    def export_quant_csv(self):
        if not self._quant_results:
            return
        method = getattr(self._method_dock, "method", None)
        name = method.name if method is not None else "method"
        unit = method.unit if method is not None else "ng/mL"
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="Export quantitation results",
            defaultextension=".csv",
            initialfile=f"{name}_results.csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.writer(handle)
                writer.writerow([
                    "Sample", "Sample Type", "Level", "Component", "Channel",
                    "Retention Time (min)", "Area", "S/N",
                    "IS Channel", "IS Retention Time (min)", "IS Area",
                    "Area Ratio", f"Calculated Concentration ({unit})",
                    "Used", "Found",
                    "Curve", "Slope", "Intercept", "R2", "Calibration Points",
                    "Status", "Note",
                ])
                for row in self._quant_results:
                    fit = self._quant_fits.get(row.analyte)
                    writer.writerow([
                        row.sample, self._quant_row_type(row), row.level,
                        row.analyte,
                        row.channel_label,
                        "" if row.rt is None else f"{row.rt:.6f}",
                        "" if row.area is None else f"{row.area:.8g}",
                        "" if row.sn is None else f"{row.sn:.6g}",
                        row.is_label,
                        "" if row.is_rt is None else f"{row.is_rt:.6f}",
                        "" if row.is_area is None else f"{row.is_area:.8g}",
                        "" if row.ratio is None else f"{row.ratio:.8g}",
                        "" if row.concentration is None else f"{row.concentration:.8g}",
                        "Yes" if row.used else "No",
                        "Yes" if row.found else "No",
                        row.curve,
                        "" if fit is None or fit.slope is None else f"{fit.slope:.8g}",
                        "" if fit is None or fit.intercept is None else f"{fit.intercept:.8g}",
                        "" if fit is None else f"{fit.r2:.6f}",
                        "" if fit is None else fit.n,
                        row.status, row.message,
                    ])
        except OSError as err:
            messagebox.showerror("Could not save", str(err), parent=self.root)
            return
        self.set_status(
            f"Exported {len(self._quant_results)} row(s) to {Path(path).name}"
        )

    def start_raw_import(self, source, typed_name=""):
        """
        Convert a raw dataset - or a folder's worth of samples - in the
        background, then load its mzML.  ``source`` is a path, or a list of
        paths that are converted into one multi-sample dataset.
        """
        if self._conversion_job is not None:
            messagebox.showinfo(
                "Conversion running",
                "Wait for the current raw conversion to finish, or cancel it.",
                parent=self.root,
            )
            return

        several = not isinstance(source, (str, os.PathLike))
        label = (
            raw_conversion.describe_sources(source) if several else Path(source).name
        )

        exe = raw_conversion.find_msconvert()
        if exe is None:
            messagebox.showerror(
                "ProteoWizard not found",
                "Peak Layer eXtractor converts raw data with ProteoWizard's msconvert.\n\n"
                "Put the ProteoWizard folder beside main.py, or choose "
                "msconvert.exe under File > Conversion settings….",
                parent=self.root,
            )
            return

        messages = queue.Queue()
        job = {
            "source": source,
            "label": label,
            "several": several,
            "typed_name": typed_name,
            "queue": messages,
            "cancel": threading.Event(),
            "result": None,
            "error": None,
            "cancelled": False,
        }
        self._conversion_job = job
        self._set_conversion_ui(True)
        self.set_status(f"Converting {label} to mzML with ProteoWizard…")

        thread = threading.Thread(
            target=self._convert_worker,
            args=(source, exe, messages, job["cancel"]),
            name="raw-conversion",
            daemon=True,
        )
        job["thread"] = thread
        thread.start()
        self.root.after(100, self._poll_conversion)

    @staticmethod
    def _convert_worker(source, exe, messages, cancel):
        """Runs on a worker thread: no Tk calls in here."""
        try:
            result = raw_conversion.convert_raw(
                source,
                msconvert=exe,
                cancel=cancel,
                progress=lambda fraction, message: messages.put(
                    ("progress", fraction, message)
                ),
            )
        except raw_conversion.RawConversionCancelled:
            messages.put(("cancelled",))
        except Exception as err:
            messages.put(("error", err))
        else:
            messages.put(("done", result))

    def _poll_conversion(self):
        job = self._conversion_job
        if job is None:
            return

        finished = False
        while True:
            try:
                kind, *payload = job["queue"].get_nowait()
            except queue.Empty:
                break

            if kind == "progress":
                fraction, message = payload
                if fraction is None:
                    if str(self.progress.cget("mode")) != "indeterminate":
                        self.progress.configure(mode="indeterminate")
                        self.progress.start(12)
                else:
                    if str(self.progress.cget("mode")) != "determinate":
                        self.progress.stop()
                        self.progress.configure(mode="determinate", maximum=100)
                    self.progress["value"] = fraction * 100
                if message:
                    self.set_status(message)
            elif kind == "done":
                job["result"] = payload[0]
                finished = True
            elif kind == "error":
                job["error"] = payload[0]
                finished = True
            elif kind == "cancelled":
                job["cancelled"] = True
                finished = True

        if finished:
            self._finish_conversion()
        else:
            self.root.after(100, self._poll_conversion)

    def _finish_conversion(self):
        job = self._conversion_job
        if job is None:
            return
        self._conversion_job = None
        self._set_conversion_ui(False)

        label = job.get("label") or Path(job["source"]).name
        several = bool(job.get("several"))
        typed_name = job["typed_name"]

        if job["cancelled"] or job["cancel"].is_set():
            self.set_status("Raw conversion cancelled.")
            return

        if job["error"] is not None:
            error = job["error"]
            tail = "\n".join(getattr(error, "log", ())) or str(error)
            detail = f"{error}\n\n{tail}"
            if len(detail) > 1800:
                detail = detail[-1800:]
            messagebox.showerror(
                "Raw conversion failed",
                f"{label}\n\n{detail}",
                parent=self.root,
            )
            self.set_status("Raw conversion failed. Check the msconvert log above.")
            return

        result = job["result"]
        if result is None:
            self.set_status("Raw conversion produced no mzML file.")
            return

        if result.cached:
            self.set_status(f"Using the mzML converted earlier from {label}.")
        else:
            self.set_status(
                f"Converted {label} to mzML "
                f"({len(result.files)} file{'s' if len(result.files) != 1 else ''})."
            )

        if self._method_dock is not None:
            self._method_dock.refresh_datasets()

        # one unreadable sample does not cost the others: say which ones failed
        failures = getattr(result, "failures", ())
        if failures:
            shown = "\n".join(f"· {name}: {message}" for name, message in failures[:8])
            if len(failures) > 8:
                shown += f"\n· … and {len(failures) - 8} more"
            messagebox.showwarning(
                "Some samples were not converted",
                f"{len(failures)} of {len(failures) + len(result.files)} dataset(s) "
                f"could not be converted:\n\n{shown}\n\n"
                "The remaining samples were converted and can be analysed.",
                parent=self.root,
            )

        if several and result.files:
            # the folder is one multi-sample dataset; the chart shows the first
            # sample while the samples list holds every converted one
            chosen = result.files[0]
        else:
            chosen = choose_converted_file(result.files, self.root, typed_name)
        if chosen is None:
            self.set_status(f"mzML files are in {result.output_dir}")
            return

        # an AB SCIEX acquisition holds several samples: use the per-sample
        # mzML name when the user did not type one
        self._load_mzml(str(chosen), typed_name or chosen.stem)

        if several:
            self.set_status(
                f"{len(result.files)} samples from {label} are ready. "
                "The chart shows the first; open the Results Table to run them all."
            )

    def cancel_conversion(self):
        if self._conversion_job is None:
            return
        self._conversion_job["cancel"].set()
        self.cancel_button.configure(state="disabled")
        self.set_status("Stopping the conversion…")

    def _set_conversion_ui(self, active):
        if active:
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=100, value=0)
            self.progress.grid()
            self.cancel_button.configure(state="normal")
            self.cancel_button.grid()
            self.root.configure(cursor="watch")
            # analysis of a previously loaded trace would fight the
            # conversion for the progress bar
            for box in (self.window_box, self.peak_box, self.fit_box, self.results_box):
                self._set_enabled(box, False)
        else:
            self.progress.stop()
            self.progress.configure(mode="indeterminate", value=0)
            self.progress.grid_remove()
            self.cancel_button.grid_remove()
            self.cancel_button.configure(state="normal")
            self.root.configure(cursor="")
            self._refresh_state()

    def conversion_settings(self):
        """Where msconvert lives and where converted mzML files are written."""
        if self._conversion_job is not None:
            return
        settings = raw_conversion.load_settings()
        found = raw_conversion.find_msconvert(use_settings=False)
        exe_text = str(settings.get("msconvert") or found or "")
        out_text = str(settings.get("output_dir") or raw_conversion.default_output_dir())

        dialog = tk.Toplevel(self.root)
        dialog.title("Conversion settings")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(False, False)

        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)

        ttk.Label(body, text="msconvert executable").grid(row=0, column=0, sticky="w")
        exe_var = tk.StringVar(value=exe_text)
        exe_entry = ttk.Entry(body, textvariable=exe_var, width=70)
        exe_entry.grid(row=1, column=0, sticky="we", pady=(4, 2))

        exe_row = ttk.Frame(body)
        exe_row.grid(row=2, column=0, sticky="we")
        ttk.Label(
            exe_row,
            text="Blank = use the ProteoWizard folder beside the app.",
            style="Hint.TLabel",
        ).pack(side="left")

        def browse_exe():
            path = filedialog.askopenfilename(
                parent=dialog,
                title="Select msconvert",
                filetypes=[("msconvert", "msconvert.exe msconvert"), ("All files", "*.*")],
            )
            if path:
                exe_var.set(path)

        ttk.Button(exe_row, text="Browse…", command=browse_exe).pack(side="right")

        ttk.Label(body, text="mzML output folder").grid(
            row=3, column=0, sticky="w", pady=(16, 0)
        )
        out_var = tk.StringVar(value=out_text)
        out_entry = ttk.Entry(body, textvariable=out_var, width=70)
        out_entry.grid(row=4, column=0, sticky="we", pady=(4, 2))

        out_row = ttk.Frame(body)
        out_row.grid(row=5, column=0, sticky="we")
        ttk.Label(
            out_row,
            text="Converted files are reused until the raw data changes.",
            style="Hint.TLabel",
        ).pack(side="left")

        def open_output():
            folder = Path(out_var.get().strip() or raw_conversion.default_output_dir())
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as err:
                messagebox.showerror("Cannot open folder", str(err), parent=dialog)
                return
            if sys.platform == "win32":
                os.startfile(folder)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])

        def browse_out():
            path = filedialog.askdirectory(
                parent=dialog, title="Select mzML output folder", mustexist=False
            )
            if path:
                out_var.set(path)

        ttk.Button(out_row, text="Open", command=open_output).pack(side="right")
        ttk.Button(out_row, text="Browse…", command=browse_out).pack(
            side="right", padx=(0, 6)
        )

        ttk.Separator(body).grid(row=6, column=0, sticky="we", pady=16)
        ttk.Label(
            body,
            text=(
                "Peak Layer eXtractor converts Thermo .raw files, AB SCIEX .wiff + .wiff.scan "
                "pairs and Waters .raw folders locally with ProteoWizard. If "
                "ProteoWizard is installed elsewhere, point the first field at its "
                "msconvert executable."
            ),
            wraplength=560,
            justify="left",
        ).grid(row=7, column=0, sticky="w")

        buttons = ttk.Frame(body)
        buttons.grid(row=8, column=0, sticky="e", pady=(16, 0))

        def save():
            exe_value = exe_var.get().strip()
            out_value = out_var.get().strip()
            if exe_value and not Path(exe_value).is_file():
                messagebox.showerror(
                    "msconvert not found",
                    f"No file exists at:\n{exe_value}",
                    parent=dialog,
                )
                return
            if out_value:
                try:
                    Path(out_value).expanduser().mkdir(parents=True, exist_ok=True)
                except OSError as err:
                    messagebox.showerror(
                        "Cannot use this folder", str(err), parent=dialog
                    )
                    return
            updated = raw_conversion.load_settings()
            updated["msconvert"] = exe_value
            updated["output_dir"] = out_value
            try:
                raw_conversion.save_settings(updated)
            except OSError as err:
                messagebox.showerror("Could not save settings", str(err), parent=dialog)
                return
            dialog.destroy()
            self.set_status("Conversion settings saved.")

        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(
            side="right", padx=(0, 8)
        )
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        exe_entry.focus_set()

    def _load_mzml(self, path, name, trace_index=None):
        try:
            traces = self._read_mzml_cached(Path(path))
        except Exception as err:
            messagebox.showerror("Cannot read mzML", f"{Path(path).name}\n\n{err}", parent=self.root)
            return False

        if not traces:
            messagebox.showwarning(
                "No chromatogram found",
                "This mzML file contains no chromatogram or MS1 spectra to plot.",
                parent=self.root,
            )
            return False

        if trace_index is not None and 0 <= trace_index < len(traces):
            # the data browser already let the user choose this peak
            chosen_index = trace_index
            trace = traces[chosen_index]
        else:
            trace = choose_trace(traces, self.root)
            chosen_index = next(
                (i for i, candidate in enumerate(traces) if candidate is trace), 0
            )
        if trace is None:
            return False

        label, times, intensities = trace
        # the analysed transition stays visible in the title and the file name
        if name == Path(path).stem:
            name = f"{name} - {label}"
        if self._load_trace(times, intensities, name, f"{Path(path).name} · {label}"):
            self._set_quick_context(Path(path), traces, chosen_index)
            return True
        return False

    def _read_mzml_cached(self, path):
        """
        Read an mzML, reusing the traces while the file is unchanged. Stepping
        through a batch would otherwise re-parse every mzML on each move.
        """
        try:
            stamp = path.stat().st_mtime
        except OSError:
            stamp = None
        cached = self._mzml_cache.get(path)
        if cached is not None and cached[0] == stamp:
            self._mzml_cache.move_to_end(path)
            return cached[1]
        traces = peak_analysis.read_mzml_traces(str(path))
        self._mzml_cache[path] = (stamp, traces)
        while len(self._mzml_cache) > 3:
            self._mzml_cache.popitem(last=False)
        return traces

    def _load_trace(self, times, values, name, source):
        time = pd.to_numeric(pd.Series(times), errors="coerce")
        signal = pd.to_numeric(pd.Series(values), errors="coerce")
        keep = time.notna() & signal.notna()
        time = time[keep].to_numpy(dtype=float)
        signal = signal[keep].to_numpy(dtype=float)

        if time.size < 5:
            messagebox.showerror(
                "Nothing to analyse",
                f"{source} holds only {time.size} usable points.",
                parent=self.root,
            )
            return False

        # a new trace is no longer part of the result that was stepped through
        self._clear_batch_runs()
        self._quant_loaded_key = None
        self._clear_quick_context()
        self.sample_name = name
        self.root.title(
            f"Peak Layer eXtractor — Quantitation — {name}"
            if self._quant_mode else f"Peak Layer eXtractor — {name}"
        )
        self.time = time
        self.raw = signal

        # every later stage starts from scratch
        self.x = self.y = self.denoised = None
        self.peak_times = self.peak_heights = None
        self.areas = []
        self.peak_tops = []
        self._fit_sigma_unit = None
        self._update_fit_hint()
        self.start = self.end = None
        self.trace_var.set(source)

        self.start_var.set(f"{time.min():.2f}")
        self.end_var.set(f"{time.max():.2f}")
        # the previous trace's overrides should not silently follow this one
        self.smooth_var.set("auto")
        self.lambda_var.set("1e10")
        self._clear_results()

        subtitle = f"{time.size:,} points · {time.min():.2f}–{time.max():.2f} min"
        self._show_analysis_figure(trace_figure(time, signal, name, subtitle), name=name)
        self._refresh_state()
        self.set_status(
            "Trace loaded. Set the analysis window and press Update (F5)."
        )
        return True

    def _threshold_base(self):
        """Tallest denoised point in the window, or raw if denoising is flat."""
        tallest = (
            float(np.max(self.denoised))
            if self.denoised is not None and self.denoised.size
            else 0.0
        )
        if not np.isfinite(tallest) or tallest <= 0:
            tallest = float(np.max(self.y)) if self.y is not None and self.y.size else 0.0
        return tallest

    def update_window(self):
        if self.time is None:
            return
        start = self._read_number(self.start_var, "Start time")
        if start is None:
            return
        end = self._read_number(self.end_var, "End time")
        if end is None:
            return
        if end <= start:
            messagebox.showerror(
                "Invalid window", "The end time has to be after the start time.", parent=self.root
            )
            return

        mask = (self.time >= start) & (self.time <= end)
        if mask.sum() < 5:
            messagebox.showerror(
                "Window too small",
                f"Only {int(mask.sum())} points fall between {start:g} and {end:g} min.\n"
                "Widen the window.",
                parent=self.root,
            )
            return

        self.start, self.end = float(start), float(end)
        self.x = self.time[mask]
        self.y = self.raw[mask]

        ok, smoothing = self._read_optional_number(
            self.smooth_var, "Smoothing", integer=True
        )
        if not ok:
            return
        ok, lamba = self._read_optional_number(self.lambda_var, "Baseline λ")
        if not ok:
            return
        if smoothing is not None and smoothing > 1 and smoothing % 2 == 0:
            smoothing += 1  # a centred moving average needs an odd window

        denoise_kwargs = {}
        if smoothing is not None:
            denoise_kwargs["smoothing"] = smoothing
        if lamba is not None:
            denoise_kwargs["lamba"] = lamba

        with self.busy("Denoising the trace…"):
            try:
                self.denoised = peak_analysis.remove_noise(self.y, **denoise_kwargs)
            except Exception as err:
                messagebox.showerror("Denoising failed", str(err), parent=self.root)
                self.denoised = None
                self._refresh_state()
                return

        self.peak_times = self.peak_heights = None
        self.areas = []
        self.peak_tops = []
        self._fit_sigma_unit = None
        self._update_fit_hint()
        self._clear_results()

        # thresholds are entered as percentages of the tallest denoised point
        # in the window, which keeps them comparable between samples
        self.prom_var.set("1")
        self.height_var.set("30")

        if smoothing is None:
            smoothing_text = "auto"
        elif smoothing <= 1:
            smoothing_text = "off"
        else:
            smoothing_text = f"{smoothing} points"

        subtitle = f"{self.x.size:,} points · {self.start:g}–{self.end:g} min"
        self._show_analysis_figure(
            signal_figure(self.x, self.y, self.denoised, self.sample_name, subtitle)
        )
        self._refresh_state()
        self.set_status(
            f"Window updated (smoothing: {smoothing_text}). "
            "Identify the peaks next, or adjust the thresholds."
        )

    def identify_peaks(self):
        if self.denoised is None:
            return
        prominence_percent = self._read_number(self.prom_var, "Prominence (%)")
        if prominence_percent is None:
            return
        height_percent = self._read_number(self.height_var, "Height (%)")
        if height_percent is None:
            return

        tallest = self._threshold_base()
        if not np.isfinite(tallest) or tallest <= 0:
            messagebox.showerror(
                "Invalid thresholds",
                "The analysed window has no positive signal to scale the "
                "thresholds against.\nWiden the window or check the trace.",
                parent=self.root,
            )
            return
        prominence = tallest * prominence_percent / 100.0
        height = tallest * height_percent / 100.0

        times, heights = peak_analysis.find_locations_peaks(
            self.x, self.denoised, prominence, height, graph=False
        )

        if len(times) == 0:
            messagebox.showwarning(
                "No peaks found",
                "No peaks passed the current prominence and height.\n"
                "Lower one of them and look again.",
                parent=self.root,
            )
            return

        found = len(times)
        if self.single_peak_var.get() and found > 1:
            # one peak per window: the peak top that is highest wins, so the
            # integrated area belongs to a single compound rather than to the
            # sum of every peak in the window
            tallest_index = int(np.argmax(heights))
            times = times[tallest_index:tallest_index + 1]
            heights = heights[tallest_index:tallest_index + 1]

        self.peak_times, self.peak_heights = times, heights
        self.areas = []
        self.peak_tops = []
        self._clear_results()

        # the fit ranges are taken from the widths of the peaks just found;
        # the sigma and gamma entries show them as multiples of that width
        limits = peak_analysis.suggest_fit_limits(self.x, self.denoised, times)
        sigma_unit = float(limits["sigma_center"])
        if not np.isfinite(sigma_unit) or sigma_unit <= 0:
            sigma_unit = 1.0
        self._fit_sigma_unit = sigma_unit
        self._update_fit_hint()
        for key, value in limits.items():
            field = "variation" if key == "peak_variation" else key
            if field in self.fit_vars:
                if field in SIGMA_SCALED_FIELDS:
                    value = value / sigma_unit
                self.fit_vars[field].set(f"{value:.4g}")

        subtitle = f"{len(times)} peaks · {self.start:g}–{self.end:g} min"
        self._show_analysis_figure(
            peaks_figure(
                self.x, self.y, self.denoised, times, heights, self.sample_name, subtitle
            )
        )
        self._refresh_state()
        if self.single_peak_var.get() and found > 1:
            self.set_status(
                f"{found} peaks passed the thresholds; only the tallest "
                "(highest peak top) was kept. The fit settings were estimated "
                "from its width."
            )
        elif self.single_peak_var.get():
            self.set_status(
                "1 peak identified. The fit settings were estimated from its width."
            )
        else:
            self.set_status(
                f"{len(times)} peaks identified. The fit settings were estimated from their widths."
            )

    def _update_fit_hint(self):
        """Show the auto σ and its Gaussian FWHM in minutes."""
        sigma = self._fit_sigma_unit
        if sigma is not None and np.isfinite(sigma) and sigma > 0:
            self.fit_hint_var.set(
                f"Auto σ = {sigma:.4g} min · FWHM ≈ {sigma * 2.3548:.4g} min"
            )
        else:
            self.fit_hint_var.set(
                "Auto σ — · FWHM ≈ — (press Identify peaks)"
            )

    def fit_peaks(self):
        if self.peak_times is None:
            return

        # the option can be ticked after Identify peaks, so apply it here too
        if self.single_peak_var.get() and len(self.peak_times) > 1:
            tallest_index = int(np.argmax(self.peak_heights))
            self.peak_times = self.peak_times[tallest_index:tallest_index + 1]
            self.peak_heights = self.peak_heights[tallest_index:tallest_index + 1]

        params = {}
        for key, label, _ in FIT_FIELDS:
            value = self._read_number(self.fit_vars[key], label)
            if value is None:
                return
            params[key] = value

        # sigma and gamma are entered as multiples of the typical peak width;
        # the optimiser and the fit windows need them in minutes
        sigma_unit = self._fit_sigma_unit
        if sigma_unit is None or not np.isfinite(sigma_unit) or sigma_unit <= 0:
            messagebox.showerror(
                "Fit settings",
                "The fit settings have not been scaled to this trace yet.\n"
                "Run Identify peaks first.",
                parent=self.root,
            )
            return
        for key in SIGMA_SCALED_FIELDS:
            params[key] *= sigma_unit

        fronted = self.fronted_var.get()  # -1 for fronted peaks, 1 for tailing

        with self.busy(f"Fitting {len(self.peak_times)} peaks…"):
            try:
                areas, unfitted = self._fit_areas(params, fronted)
            except Exception as err:
                messagebox.showerror("Fitting failed", str(err), parent=self.root)
                return

        if not areas:
            messagebox.showerror(
                "Fitting failed",
                "None of the identified peaks could be fitted.\n"
                "Try relaxing the sigma and gamma limits.",
                parent=self.root,
            )
            return

        self.areas = areas
        # a chromatogram's retention time is the top of the peak, which for a
        # skewed fit is not the center parameter the optimiser settled on
        self.peak_tops = peak_analysis.n_expgaus_apexes(self.x, len(areas), areas)
        total_area = sum(peak[4] for peak in areas)
        percents = [
            (peak[4] / total_area * 100) if total_area else 0.0 for peak in areas
        ]

        subtitle = f"{len(areas)} peaks fitted · total area {total_area:.4g}"
        self._show_analysis_figure(
            fit_figure(
                self.x, self.y, self.denoised, areas, self.sample_name, subtitle,
                show_labels=bool(self.label_centres.get()),
            )
        )
        self._fill_results(self.peak_tops, areas, percents)
        self._refresh_state()
        self.set_status(
            f"{len(areas)} peaks fitted · total area {total_area:.4g}. "
            "Peak areas are listed below."
        )

        if unfitted:
            messagebox.showwarning(
                "Some peaks could not be fitted",
                f"{unfitted} of {len(self.peak_times)} identified peaks could not be fitted "
                "and are missing from the table.\n"
                "Try widening the window or relaxing the sigma and gamma limits.",
                parent=self.root,
            )

    def _fit_areas(self, params, fronted):
        """
        Fit each group of peaks in its own window, returning the fitted peaks
        and how many of them had to be dropped.
        """
        windows = peak_analysis.find_peak_windows(
            self.x, self.denoised, self.peak_times, self.peak_heights,
            self.start, self.end, margin=20 * params["sigma_center"],
        )
        fit_kwargs = dict(
            peak_variation=params["variation"],
            gamma_min=params["gamma_min"] * fronted,
            gamma_max=params["gamma_max"] * fronted,
            gamma_center=fronted * params["gamma_center"],
            sigma_min=params["sigma_min"],
            sigma_max=params["sigma_max"],
            sigma_center=params["sigma_center"],
        )

        areas = []
        unfitted = 0
        for locations, heights, bounds in windows:
            if len(locations) == 0:
                continue
            mask = (self.x >= bounds[0]) & (self.x < bounds[1])
            sub_x, sub_y = self.x[mask], self.denoised[mask]
            # bemg carries the sign of gamma: with the negative gamma used for
            # fronted peaks its curve is negative, so the amplitude has to be
            # negative as well. Negating the heights also flips the amplitude
            # bounds and starting value built inside model_n_expgaus.
            fit_heights = [-h for h in heights] if fronted < 0 else heights
            try:
                fitted = peak_analysis.model_n_expgaus(
                    sub_x, sub_y, len(locations), locations, fit_heights, **fit_kwargs
                )
            except Exception:
                fitted = None

            if fitted is None or len(fitted) != len(locations):
                # fitting several peaks at once can fail on a short or noisy
                # window; one peak at a time keeps the rest of the trace
                fitted = []
                for location, peak_height in zip(locations, fit_heights):
                    try:
                        single = peak_analysis.model_n_expgaus(
                            sub_x, sub_y, 1, [location], [peak_height], **fit_kwargs
                        )
                    except Exception:
                        single = None
                    if single:
                        fitted += single
                    else:
                        unfitted += 1
            areas += fitted
        return areas, unfitted

    # -------------------------------------------------------------- display
    def show_peaks_chart(self):
        if self.peak_times is None:
            return
        subtitle = f"{len(self.peak_times)} peaks · {self.start:g}–{self.end:g} min"
        self._show_analysis_figure(
            peaks_figure(
                self.x, self.y, self.denoised, self.peak_times, self.peak_heights,
                self.sample_name, subtitle,
            )
        )
        self.set_status("Showing the identified peaks. Fit them again, or adjust the thresholds.")

    def _set_dragmode(self, mode):
        """Switch the chart's default drag between zoom and pan."""
        figure = self.chart.last_figure
        if figure is None:
            return
        figure.update_layout(dragmode=mode)
        self.chart.show(figure)
        self.set_status(f"Drag to {mode}.")

    def chart_open_browser(self):
        self.chart.open_in_browser()

    def _fill_results(self, tops, areas, percents):
        self.tree.delete(*self.tree.get_children())
        noise = peak_analysis.noise_level(self.denoised)
        for index, peak in enumerate(areas):
            height = float(tops[index][1])
            sn = height / noise if noise and height > 0 else None
            self.tree.insert(
                "", "end",
                values=(
                    f"{tops[index][0]:.3f}",
                    self._format_area(peak[4], 4),
                    self._format_sn(sn),
                    f"{percents[index]:.2f}",
                ),
            )
        if areas:
            total = sum(peak[4] for peak in areas)
            self.results_summary.configure(
                text=f"{len(areas)} peaks · total area {self._format_area(total, 4)}"
            )
            self.results_box.grid()

    def _clear_results(self):
        self.tree.delete(*self.tree.get_children())
        self.results_summary.configure(text="")
        self.results_box.grid_remove()

    def _on_close(self):
        """Stop a running msconvert or method before the window goes away."""
        if self._method_dock is not None:
            self._method_dock.shutdown()
        job = self._conversion_job
        if job is not None:
            job["cancel"].set()
            thread = job.get("thread")
            if thread is not None:
                thread.join(timeout=5)
            self._conversion_job = None
        self.root.destroy()

    def show_about(self):
        messagebox.showinfo(
            "About Peak Layer eXtractor",
            "Peak Layer eXtractor fits exponential-gaussian models to HPLC and LC-MS "
            "chromatograms.\n\n"
            "Raw Thermo, AB SCIEX and Waters data is converted to mzML on this "
            "computer with the bundled ProteoWizard build; no mzML upload or "
            "manual conversion is needed.\n\n"
            "Charts are drawn with plotly: drag to zoom, scroll to zoom, "
            "double-click to reset.",
            parent=self.root,
        )

    # ---------------------------------------------------------------- state
    def _refresh_state(self):
        # a loaded trace is enough to open its window; peak detection needs the
        # denoised signal, and the fit needs identified peaks
        loaded = self.time is not None
        detected = self.peak_times is not None and len(self.peak_times) > 0
        fitted = bool(self.areas)

        self._set_enabled(self.window_box, loaded)
        self._set_enabled(self.peak_box, self.denoised is not None)
        self._set_enabled(self.fit_box, detected)
        self._set_enabled(self.results_box, fitted)

    def _set_enabled(self, widget, enabled):
        """Enable or disable a whole section, including its children."""
        state = "normal" if enabled else "disabled"
        for child in widget.winfo_children():
            try:
                if isinstance(child, (ttk.Entry, ttk.Button, ttk.Checkbutton, tk.Checkbutton)):
                    child.configure(state=state)
            except tk.TclError:
                pass
            self._set_enabled(child, enabled)

    def set_status(self, message):
        self.status_var.set(message)
        self.root.update_idletasks()

    @contextmanager
    def busy(self, message):
        """Show that work is running, and give the window back afterwards."""
        self.status_var.set(message)
        self.progress.grid()
        self.progress.start(12)
        self.root.configure(cursor="watch")
        self.root.update_idletasks()
        try:
            yield
        finally:
            self.progress.stop()
            self.progress.grid_remove()
            self.root.configure(cursor="")

    def _read_number(self, var, label):
        raw = str(var.get()).strip().replace(",", ".")
        try:
            value = float(raw)
        except ValueError:
            messagebox.showerror(
                "Invalid input", f"{label} has to be a number (got “{var.get()}”).", parent=self.root
            )
            return None
        if not np.isfinite(value) or value <= 0:
            messagebox.showerror(
                "Invalid input", f"{label} has to be a number above zero.", parent=self.root
            )
            return None
        return value

    def _read_optional_number(self, var, label, integer=False):
        """
        Read a field that may be set to "auto" or left blank to keep the
        automatic value. Returns (ok, value); value is None for auto/blank.
        """
        raw = str(var.get()).strip().replace(",", ".")
        if not raw or raw.lower() == "auto":
            return True, None
        try:
            value = float(raw)
        except ValueError:
            messagebox.showerror(
                "Invalid input", f"{label} has to be a number (got “{var.get()}”).", parent=self.root
            )
            return False, None
        if not np.isfinite(value) or value <= 0:
            messagebox.showerror(
                "Invalid input", f"{label} has to be a number above zero.", parent=self.root
            )
            return False, None
        if integer and value != int(value):
            messagebox.showerror(
                "Invalid input", f"{label} has to be a whole number of samples.", parent=self.root
            )
            return False, None
        return True, int(value) if integer else value


def main():
    make_dpi_aware()
    root = tk.Tk()
    MainWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
