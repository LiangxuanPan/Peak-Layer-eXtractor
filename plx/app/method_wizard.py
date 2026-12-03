#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quantitation dock for Peak Layer eXtractor.

This is the MultiQuant 3.0 workflow, step for step.  File > New Results Table
opens a five-page wizard beside the chart:

    1 · Select Samples              which converted samples join the table
    2 · Create / Choose Method      new method or an existing .json file
    3 · Select Representative Sample  the sample used to tune the method
    4 · Define Components           analytes and internal standards
    5 · Define Integration          window, detection, fit, regression, unit

**Finish** integrates every sample and creates the Results Table under the
chart.  Peak Review, Calibration Curve and Statistics then work from that
table without leaving the window.

The integration algorithm itself is unchanged: every analyte is still fitted
with the exponential-gaussian layer model in :mod:`batch`.
"""

from __future__ import annotations

import math
import queue
import threading
import tkinter as tk
from dataclasses import replace
from idlelib.tooltip import Hovertip
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from plx.core import batch
from plx.core import peak_analysis
from plx.core import quantitation
from plx.core import raw_conversion
from plx.app.table_view import GridTable


STEPS = (
    ("Select Samples", "Pick the samples that join the results table."),
    ("Create / Choose Method", "Start a new method or open an existing one."),
    ("Select Representative Sample", "Tune the method on one suitable sample."),
    ("Define Components", "Name the analytes and their internal standards."),
    ("Define Integration", "Window, detection, fit, regression and units."),
)


class MethodDock:
    """Create a Results Table the way MultiQuant does, then keep it editable."""

    def __init__(self, parent, app, initial: dict | None = None):
        self.parent = parent
        self.app = app
        self.initial = initial or {}
        self.datasets = raw_conversion.list_converted()
        self.dataset: raw_conversion.ConvertedDataset | None = None
        self._channel_sample: Path | None = None
        self._channel_entries: list[tuple[str, int]] = []
        self._trace_cache: dict[Path, list[tuple[str, int]]] = {}
        self._channels_for: Path | None = None
        # a dataset that has just been chosen starts with every sample checked
        self._default_all_samples = True
        self._sample_dataset = None

        self.method = quantitation.QuantMethod()
        self._sample_markers: dict[Path, quantitation.MethodSample] = {}
        # the samples of the Results Table; a later re-run uses this fixed list
        self._batch_markers: list[quantitation.MethodSample] = []

        self._queue: queue.Queue = queue.Queue()
        self._cancel = threading.Event()
        self._worker: threading.Thread | None = None
        self._running = False
        self._closing = False
        self._total_runs = 0
        self._completed_rows = 0
        # Tk callback that drains the worker queue, and the id of the current
        # run so messages from an abandoned worker can be ignored
        self._poll_job = None
        self._run_token = 0

        self._page = 0
        self._mode = "wizard"       # wizard | results
        self._method_source = tk.StringVar(value="new")
        # component currently loaded by the integration page, so selecting it
        # again does not reload a chart that is already showing it
        self._opened_integration = None

        self._component_queue: queue.Queue = queue.Queue()
        self._component_cancel = threading.Event()
        self._component_worker: threading.Thread | None = None
        self._component_running = False

        self.top = ttk.Frame(parent)
        self.top.columnconfigure(0, weight=1)
        self.top.rowconfigure(0, weight=1)

        self._build_body()
        self._build_footer()

        if self.datasets:
            self._fill_datasets()
            self._set_default_levels()
        else:
            self._show_no_data()

        self._show_page(0)
        self.top.bind("<Escape>", lambda event: self._on_close())

    def shutdown(self):
        self._closing = True
        self._cancel.set()
        self._component_cancel.set()
        self._stop_poll()

    # ---------------------------------------------------------------- layout
    def _build_body(self):
        body = ttk.Frame(self.top)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        canvas = tk.Canvas(
            body,
            highlightthickness=0,
            borderwidth=0,
            background=self.app.root.cget("background"),
        )
        scroll = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.body_canvas = canvas

        inner = ttk.Frame(canvas, padding=(10, 8, 10, 10))
        inner.columnconfigure(0, weight=1)
        self._body_inner = inner
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        self._body_window = window
        inner.bind(
            "<Configure>",
            lambda event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind("<Configure>", self._on_body_resize)

        header = ttk.Frame(inner)
        header.grid(row=0, column=0, sticky="we", pady=(0, 8))
        header.columnconfigure(0, weight=1)
        self.step_var = tk.StringVar()
        ttk.Label(
            header, textvariable=self.step_var,
            font=("", 12, "bold"),
        ).grid(row=0, column=0, sticky="w")
        self.step_hint_var = tk.StringVar()
        ttk.Label(
            header, textvariable=self.step_hint_var, style="Hint.TLabel",
            wraplength=340,
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        self.pages_host = ttk.Frame(inner)
        self.pages_host.grid(row=1, column=0, sticky="nsew")
        self.pages_host.columnconfigure(0, weight=1)

        self.pages = []
        builders = (
            self._build_page_samples,
            self._build_page_method,
            self._build_page_representative,
            self._build_page_components,
            self._build_page_integration,
        )
        for page in builders:
            frame = ttk.Frame(self.pages_host)
            # every page's box uses sticky="we"; without a weighted column
            # the box keeps its natural width (Select Samples only ~300 px)
            # and leaves a blank strip when the dock is dragged wider
            frame.columnconfigure(0, weight=1)
            frame.grid(row=0, column=0, sticky="nsew")
            page(frame)
            self.pages.append(frame)

        self.results_panel = self._build_results_panel(inner)
        self.results_panel.grid(row=1, column=0, sticky="nsew")

        self._bind_wheel(inner, canvas)

    def _on_body_resize(self, event):
        """Make the dock content follow the sash when its width changes."""
        self.body_canvas.itemconfigure(self._body_window, width=event.width)
        # keep hint labels inside the visible width; without this they would
        # still wrap at their build-time width when the pane is dragged wider
        self._set_wraplengths(max(240, event.width - 40))

    def _set_wraplengths(self, width: int):
        """Re-wrap only labels that opted into wrapping (dialogs are separate)."""
        def walk(widget):
            for child in widget.winfo_children():
                if isinstance(child, ttk.Label):
                    try:
                        if int(float(child.cget("wraplength"))) > 0:
                            child.configure(wraplength=width)
                    except (tk.TclError, TypeError, ValueError):
                        pass
                walk(child)

        walk(self._body_inner)

    def _build_results_panel(self, parent):
        panel = ttk.Frame(parent)
        panel.columnconfigure(0, weight=1)

        ttk.Label(
            panel, text="Results Table",
            font=("", 12, "bold"),
        ).grid(row=0, column=0, sticky="w")
        self.results_summary_var = tk.StringVar()
        ttk.Label(
            panel, textvariable=self.results_summary_var, style="Hint.TLabel",
            wraplength=340, justify="left",
        ).grid(row=1, column=0, sticky="w", pady=(4, 10))

        ttk.Label(
            panel,
            text=(
                "The table under the chart holds every sample × component. "
                "Use Peak Review, Calibration Curve and Statistics there to "
                "check and adjust the integrations."
            ),
            style="Hint.TLabel", wraplength=340, justify="left",
        ).grid(row=2, column=0, sticky="w", pady=(0, 12))

        self.modify_button = ttk.Button(
            panel, text="Modify Method…", command=self._reopen_integration
        )
        self.modify_button.grid(row=3, column=0, sticky="we")
        self.rerun_button = ttk.Button(
            panel, text="Run Again", command=self._rerun_batch
        )
        self.rerun_button.grid(row=4, column=0, sticky="we", pady=(4, 0))
        self.results_save_button = ttk.Button(
            panel, text="Save Method…", command=self._save_method
        )
        self.results_save_button.grid(row=5, column=0, sticky="we", pady=(4, 0))
        # a new table is started from File → New Results Table… (Ctrl+N)
        return panel

    def _bind_wheel(self, widget, canvas):
        """Scroll the dock with the wheel, except over lists and combos."""
        # the sample checkbox list scrolls its own rows instead
        if widget in (
            getattr(self, "sample_canvas", None),
            getattr(self, "sample_rows_frame", None),
            getattr(self, "analyte_channel_canvas", None),
            getattr(self, "analyte_channel_rows_frame", None),
        ):
            return
        if isinstance(widget, (GridTable, tk.Listbox, ttk.Combobox, tk.Canvas)):
            return
        widget.bind(
            "<MouseWheel>",
            lambda event: canvas.yview_scroll(int(-event.delta / 120), "units"),
        )
        for child in widget.winfo_children():
            self._bind_wheel(child, canvas)

    # ------------------------------------------------------- page 1: samples
    def _build_page_samples(self, parent):
        box = ttk.LabelFrame(parent, text="Select Samples", padding=(8, 6))
        box.grid(row=0, column=0, sticky="we")
        box.columnconfigure(0, weight=1)

        ttk.Label(box, text="Converted raw dataset").grid(row=0, column=0, sticky="w")
        self.dataset_combo = ttk.Combobox(box, state="readonly")
        self.dataset_combo.grid(row=1, column=0, sticky="we", pady=(2, 6))
        self.dataset_combo.bind("<<ComboboxSelected>>", self._on_dataset)

        header = ttk.Frame(box)
        header.grid(row=2, column=0, sticky="we")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="Samples (selected join the table)").grid(
            row=0, column=0, sticky="w"
        )
        self.samples_all_button = ttk.Button(
            header, text="All", width=4,
            command=lambda: self._set_all_samples(True),
        )
        self.samples_all_button.grid(row=0, column=1, padx=(4, 2))
        self.samples_none_button = ttk.Button(
            header, text="None", width=5,
            command=lambda: self._set_all_samples(False),
        )
        self.samples_none_button.grid(row=0, column=2)

        # one checkbox per sample: checked samples join the results table.
        # The list scrolls inside the page because a dataset can hold dozens
        # of samples.
        holder = ttk.Frame(box)
        holder.grid(row=3, column=0, sticky="nsew", pady=(2, 6))
        holder.columnconfigure(0, weight=1)
        holder.rowconfigure(0, weight=1)
        self.sample_canvas = tk.Canvas(
            holder, height=190, highlightthickness=0, borderwidth=0,
            background=self.app.root.cget("background"),
        )
        sample_scroll = ttk.Scrollbar(
            holder, orient="vertical", command=self.sample_canvas.yview
        )
        self.sample_canvas.configure(yscrollcommand=sample_scroll.set)
        self.sample_rows_frame = ttk.Frame(self.sample_canvas)
        self.sample_rows_frame.columnconfigure(0, weight=1)
        self._sample_window = self.sample_canvas.create_window(
            (0, 0), window=self.sample_rows_frame, anchor="nw"
        )
        self.sample_rows_frame.bind(
            "<Configure>",
            lambda event: self.sample_canvas.configure(
                scrollregion=self.sample_canvas.bbox("all")
            ),
        )
        self.sample_canvas.bind(
            "<Configure>",
            lambda event: self.sample_canvas.itemconfigure(
                self._sample_window, width=event.width
            ),
        )
        self.sample_canvas.grid(row=0, column=0, sticky="nsew")
        sample_scroll.grid(row=0, column=1, sticky="ns")
        self.sample_canvas.bind("<MouseWheel>", self._on_sample_wheel)
        self.sample_rows_frame.bind("<MouseWheel>", self._on_sample_wheel)
        self._sample_checkbuttons: list[ttk.Checkbutton] = []
        self._sample_vars: list[tk.IntVar] = []

        # the four role buttons share the full width of the sample table and
        # keep sharing it when the wizard pane is resized
        roles = ttk.Frame(box)
        roles.grid(row=4, column=0, sticky="we")
        for column in range(4):
            roles.columnconfigure(column, weight=1, uniform="roles")
        self.standard_button = ttk.Button(
            roles, text="Std…", command=self._mark_standard
        )
        self.unknown_button = ttk.Button(
            roles, text="Unknown",
            command=lambda: self._mark(quantitation.ROLE_UNKNOWN),
        )
        self.qc_button = ttk.Button(
            roles, text="QC…", command=self._mark_qc,
        )
        self.levels_button = ttk.Button(
            roles, text="Levels…", command=self._edit_levels
        )
        for column, button in enumerate((
            self.standard_button, self.unknown_button, self.qc_button,
            self.levels_button,
        )):
            # the same padding on every button keeps the four the same width
            button.grid(row=0, column=column, sticky="we", padx=2)

        self.sample_hint = ttk.Label(
            box, text="", style="Hint.TLabel", wraplength=340, justify="left"
        )
        self.sample_hint.grid(row=5, column=0, sticky="w", pady=(5, 0))

        self._sample_inputs = [
            self.standard_button, self.unknown_button, self.qc_button,
            self.levels_button, self.samples_all_button, self.samples_none_button,
        ]

    # -------------------------------------------------------- page 2: method
    def _build_page_method(self, parent):
        box = ttk.LabelFrame(parent, text="Create / Choose Method", padding=(8, 6))
        box.grid(row=0, column=0, sticky="we")
        box.columnconfigure(0, weight=1)

        ttk.Radiobutton(
            box, text="Create new method", value="new",
            variable=self._method_source, command=self._update_method_page,
        ).grid(row=0, column=0, sticky="w")
        self.load_button = ttk.Button(
            box, text="Load method…", command=self._load_method
        )
        self.load_button.grid(row=1, column=0, sticky="we", pady=(6, 0))
        existing = ttk.Frame(box)
        existing.grid(row=2, column=0, sticky="w", pady=(2, 0))
        ttk.Radiobutton(
            existing, text="Choose existing method", value="existing",
            variable=self._method_source, command=self._update_method_page,
        ).pack(side="left")

        ttk.Separator(box).grid(row=3, column=0, sticky="we", pady=10)

        ttk.Label(box, text="Method name").grid(row=4, column=0, sticky="w")
        self.name_var = tk.StringVar(value="Method")
        self.name_entry = ttk.Entry(box, textvariable=self.name_var)
        self.name_entry.grid(row=5, column=0, sticky="we", pady=(2, 8))

        ttk.Label(box, text="Concentration units").grid(row=6, column=0, sticky="w")
        self.unit_var = tk.StringVar(value="ng/mL")
        self.unit_entry = ttk.Entry(box, textvariable=self.unit_var)
        self.unit_entry.grid(row=7, column=0, sticky="we", pady=(2, 8))

        algorithm = ttk.LabelFrame(box, text="Integration algorithm", padding=(8, 6))
        algorithm.grid(row=8, column=0, sticky="we", pady=(4, 0))
        ttk.Label(
            algorithm,
            text=(
                "Fixed exponential-gaussian layer model. Each component is "
                "fitted inside its retention-time window; the largest fitted "
                "peak is reported."
            ),
            style="Hint.TLabel", wraplength=330, justify="left",
        ).pack(anchor="w")

        self.method_hint = ttk.Label(
            box, text="", style="Hint.TLabel", wraplength=340, justify="left"
        )
        self.method_hint.grid(row=9, column=0, sticky="w", pady=(8, 0))

    # ------------------------------------------------- page 3: representative
    def _build_page_representative(self, parent):
        box = ttk.LabelFrame(
            parent, text="Select Representative Sample", padding=(8, 6)
        )
        box.grid(row=0, column=0, sticky="we")
        box.columnconfigure(0, weight=1)

        # the step hint above already explains what the page is for, so the
        # page only labels its two controls
        ttk.Label(box, text="Representative sample").grid(row=0, column=0, sticky="w")
        self.representative_combo = ttk.Combobox(box, state="readonly")
        self.representative_combo.grid(row=1, column=0, sticky="we", pady=(2, 8))
        self.representative_combo.bind(
            "<<ComboboxSelected>>", self._on_representative
        )

        ttk.Label(box, text="Chromatograms / transitions").grid(
            row=2, column=0, sticky="w"
        )
        frame, self.channel_list = self._listbox(box, height=7)
        frame.grid(row=3, column=0, sticky="nsew", pady=(2, 6))

        self.representative_hint = ttk.Label(
            box, text="", style="Hint.TLabel", wraplength=340, justify="left"
        )
        self.representative_hint.grid(row=4, column=0, sticky="w", pady=(4, 0))

    # ----------------------------------------------------- page 4: components
    def _build_page_components(self, parent):
        box = ttk.LabelFrame(parent, text="Define Components", padding=(8, 6))
        box.grid(row=0, column=0, sticky="we")
        box.columnconfigure(0, weight=1)

        ttk.Label(
            box,
            text=(
                "Double-click a component to edit its name and internal standard. "
                "Ctrl/Shift-click to select multiple components for Remove."
            ),
            style="Hint.TLabel", wraplength=340, justify="left",
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))

        header = ttk.Frame(box)
        header.grid(row=1, column=0, sticky="we")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="Chromatograms of the representative sample").grid(
            row=0, column=0, sticky="w"
        )
        self.channels_all_button = ttk.Button(
            header, text="All", width=4,
            command=lambda: self._set_all_channels(True),
        )
        self.channels_all_button.grid(row=0, column=1, padx=(4, 2))
        self.channels_none_button = ttk.Button(
            header, text="None", width=5,
            command=lambda: self._set_all_channels(False),
        )
        self.channels_none_button.grid(row=0, column=2)

        # one checkbox per transition: the checked ones become components.
        # This list is separate from the one on the representative-sample page
        # and is rebuilt whenever that sample changes.
        holder = ttk.Frame(box)
        holder.grid(row=2, column=0, sticky="nsew", pady=(2, 6))
        holder.columnconfigure(0, weight=1)
        holder.rowconfigure(0, weight=1)
        self.analyte_channel_canvas = tk.Canvas(
            holder, height=170, highlightthickness=0, borderwidth=0,
            background=self.app.root.cget("background"),
        )
        channel_scroll = ttk.Scrollbar(
            holder, orient="vertical", command=self.analyte_channel_canvas.yview
        )
        self.analyte_channel_canvas.configure(
            yscrollcommand=channel_scroll.set
        )
        self.analyte_channel_rows_frame = ttk.Frame(self.analyte_channel_canvas)
        self.analyte_channel_rows_frame.columnconfigure(0, weight=1)
        self._channel_window = self.analyte_channel_canvas.create_window(
            (0, 0), window=self.analyte_channel_rows_frame, anchor="nw"
        )
        self.analyte_channel_rows_frame.bind(
            "<Configure>",
            lambda event: self.analyte_channel_canvas.configure(
                scrollregion=self.analyte_channel_canvas.bbox("all")
            ),
        )
        self.analyte_channel_canvas.bind(
            "<Configure>",
            lambda event: self.analyte_channel_canvas.itemconfigure(
                self._channel_window, width=event.width
            ),
        )
        self.analyte_channel_canvas.grid(row=0, column=0, sticky="nsew")
        channel_scroll.grid(row=0, column=1, sticky="ns")
        self.analyte_channel_canvas.bind(
            "<MouseWheel>", self._on_channel_wheel
        )
        self.analyte_channel_rows_frame.bind(
            "<MouseWheel>", self._on_channel_wheel
        )
        self._channel_checkbuttons: list[ttk.Checkbutton] = []
        self._channel_vars: list[tk.IntVar] = []

        self.add_button = ttk.Button(
            box, text="Add selected as analytes", command=self._add_channels
        )
        self.add_button.grid(row=3, column=0, sticky="we", pady=(0, 8))

        table = ttk.Frame(box)
        table.grid(row=4, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        columns = ("name", "channel", "is")
        self.analyte_tree = GridTable(
            table, columns=columns, show="headings", height=7, selectmode="extended"
        )
        headings = {
            "name": "Component", "channel": "Channel",
            "is": "Internal standard",
        }
        widths = {"name": 110, "channel": 150, "is": 100}
        for key in columns:
            self.analyte_tree.heading(key, text=headings[key])
            self.analyte_tree.column(
                key, width=widths[key], minwidth=50,
                anchor="w", stretch=key == "channel",
            )
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.analyte_tree.yview)
        self.analyte_tree.configure(yscrollcommand=scroll.set)
        self.analyte_tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.analyte_tree.bind(
            "<Double-Button-1>", lambda event: self._edit_selected()
        )
        self.analyte_tree.bind("<<TreeviewSelect>>", self._update_buttons)

        buttons = ttk.Frame(box)
        buttons.grid(row=5, column=0, sticky="we", pady=(6, 0))
        self.edit_button = ttk.Button(
            buttons, text="Edit selected…", command=self._edit_selected,
            state="disabled",
        )
        self.edit_button.pack(side="left")
        self.remove_button = ttk.Button(
            buttons, text="Remove", command=self._remove_selected, state="disabled"
        )
        self.remove_button.pack(side="left", padx=(4, 0))
        Hovertip(
            self.remove_button,
            "Remove all selected components.\n"
            "Ctrl-click to add rows, Shift-click to select a range.",
        )

        self.component_hint = ttk.Label(
            box, text="", style="Hint.TLabel", wraplength=340, justify="left"
        )
        self.component_hint.grid(row=6, column=0, sticky="w", pady=(6, 0))

    # ---------------------------------------------------- page 5: integration
    def _build_page_integration(self, parent):
        box = ttk.LabelFrame(
            parent, text="Define Integration", padding=(8, 6)
        )
        box.grid(row=0, column=0, sticky="we")
        box.columnconfigure(0, weight=1)

        ttk.Label(box, text="Component").grid(row=0, column=0, sticky="w")
        self.integration_combo = ttk.Combobox(box, state="readonly")
        self.integration_combo.grid(row=1, column=0, sticky="we", pady=(2, 6))
        self.integration_combo.bind(
            "<<ComboboxSelected>>", self._on_integration_component
        )

        tune = ttk.Frame(box)
        tune.grid(row=2, column=0, sticky="we", pady=(0, 6))
        self.integration_prev_button = ttk.Button(
            tune, text="‹ Prev", width=6,
            command=lambda: self._step_integration(-1), state="disabled",
        )
        self.integration_prev_button.pack(side="left")
        self.integration_next_button = ttk.Button(
            tune, text="Next ›", width=6,
            command=lambda: self._step_integration(1), state="disabled",
        )
        self.integration_next_button.pack(side="left", padx=(4, 6))
        self.open_chart_button = ttk.Button(
            tune, text="Reload",
            command=lambda: self._open_analyte_in_chart(force=True),
            state="disabled",
        )
        self.open_chart_button.pack(side="left")
        self.use_chart_button = ttk.Button(
            tune, text="Use chart settings", command=self._use_chart_settings,
            state="disabled",
        )
        self.use_chart_button.pack(side="left", padx=(4, 0))
        Hovertip(
            self.integration_prev_button,
            "Switch to the previous component and load it in the chart.",
        )
        Hovertip(
            self.integration_next_button,
            "Switch to the next component and load it in the chart.",
        )
        Hovertip(
            self.open_chart_button,
            "Reload the selected component's channel and settings in the chart.",
        )

        self.component_window_var = tk.StringVar()
        ttk.Label(
            box, textvariable=self.component_window_var, style="Hint.TLabel",
            wraplength=340,
        ).grid(row=3, column=0, sticky="w", pady=(0, 6))

        ttk.Label(
            box,
            text="All integration parameters are in the panel beside the chart. "
                 "Tune them there, then press Use chart settings to keep them "
                 "for this component and every sample.",
            style="Hint.TLabel", wraplength=420, justify="left",
        ).grid(row=4, column=0, sticky="w", pady=(0, 8))

        # These aliases let _read_settings/_load_method use the chart's
        # current values without duplicating the input widgets on this page.
        self.smooth_var = self.app.smooth_var
        self.lambda_var = self.app.lambda_var
        self.prom_var = self.app.prom_var
        self.height_var = self.app.height_var
        self.fronted_var = self.app.fronted_var
        self.single_peak_var = self.app.single_peak_var

        regression = ttk.LabelFrame(box, text="Regression", padding=(8, 6))
        regression.grid(row=5, column=0, sticky="we", pady=(10, 0))
        ttk.Label(regression, text="Parameter").grid(row=0, column=0, sticky="w")
        self.parameter_combo = ttk.Combobox(
            regression, state="disabled", values=["Area"], width=8
        )
        self.parameter_combo.current(0)
        self.parameter_combo.grid(row=0, column=1, padx=(6, 10))
        ttk.Label(regression, text="Fit").grid(row=0, column=2, sticky="w")
        self.curve_combo = ttk.Combobox(
            regression, state="readonly", width=20,
            values=[quantitation.CURVE_LABELS[m] for m in quantitation.CURVE_MODES],
        )
        self.curve_combo.current(0)
        self.curve_combo.grid(row=0, column=3, padx=(6, 0))
        ttk.Label(regression, text="Weighting").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.weight_combo = ttk.Combobox(
            regression, state="readonly", width=10,
            values=[quantitation.WEIGHT_LABELS[w] for w in quantitation.WEIGHTS],
        )
        self.weight_combo.current(1)
        self.weight_combo.grid(row=1, column=1, padx=(6, 10), pady=(6, 0))

        files = ttk.Frame(box)
        files.grid(row=6, column=0, sticky="we", pady=(10, 0))
        self.save_button = ttk.Button(
            files, text="Save method…", command=self._save_method
        )
        self.save_button.pack(side="left")

        self._integration_inputs = [
            self.curve_combo, self.weight_combo,
            self.name_entry, self.unit_entry,
        ]

    # ---------------------------------------------------------------- footer
    def _build_footer(self):
        footer = ttk.Frame(self.top, padding=(10, 6, 10, 10))
        footer.grid(row=1, column=0, sticky="we")
        footer.columnconfigure(0, weight=1)

        self.job_var = tk.StringVar(value="Select samples and components.")
        ttk.Label(footer, textvariable=self.job_var, style="Hint.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.status_var = tk.StringVar(value="")
        ttk.Label(
            footer, textvariable=self.status_var, style="Hint.TLabel",
            wraplength=340, justify="left",
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        self.progress = ttk.Progressbar(footer, mode="determinate")
        self.progress.grid(row=2, column=0, sticky="we", pady=(5, 0))
        self.progress.grid_remove()

        buttons = ttk.Frame(footer)
        buttons.grid(row=3, column=0, sticky="e", pady=(6, 0))
        self.hide_button = ttk.Button(
            buttons, text="Hide", command=self._on_close
        )
        self.hide_button.pack(side="right")
        self.cancel_button = ttk.Button(
            buttons, text="Stop run", command=self._cancel_run, state="disabled"
        )
        self.cancel_button.pack(side="right", padx=(0, 6))
        Hovertip(
            self.cancel_button,
            "Stop the batch immediately.\n"
            "Rows already produced are kept; the fit in progress is discarded.",
        )

        self.finish_button = ttk.Button(
            buttons, text="Finish", style="Accent.TButton", command=self._finish
        )
        self.finish_button.pack(side="right", padx=(0, 6))
        self.next_button = ttk.Button(
            buttons, text="Next ›", width=8, command=lambda: self._step(1)
        )
        self.next_button.pack(side="right", padx=(0, 6))
        self.back_button = ttk.Button(
            buttons, text="‹ Back", width=8, command=lambda: self._step(-1)
        )
        self.back_button.pack(side="right", padx=(0, 6))

    def _listbox(self, parent, height=5):
        frame = ttk.Frame(parent)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        listbox = tk.Listbox(
            frame,
            height=height,
            selectmode="extended",
            exportselection=False,
            activestyle="none",
            borderwidth=1,
            relief="solid",
            highlightthickness=0,
            selectbackground="#2a78d6",
            selectforeground="#ffffff",
        )
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=listbox.yview)
        listbox.configure(yscrollcommand=scrollbar.set)
        listbox.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        return frame, listbox

    # ------------------------------------------------------------ navigation
    def _pack_wizard_nav(self):
        """Put Back / Next / Finish back after the results panel hid them."""
        for button in (self.finish_button, self.next_button, self.back_button):
            button.pack_forget()
        self.finish_button.pack(side="right", padx=(0, 6))
        self.next_button.pack(side="right", padx=(0, 6))
        self.back_button.pack(side="right", padx=(0, 6))

    def _show_page(self, index):
        index = max(0, min(index, len(self.pages) - 1))
        self._page = index
        self._mode = "wizard"
        self.results_panel.grid_remove()
        for position, frame in enumerate(self.pages):
            if position == index:
                frame.grid()
            else:
                frame.grid_remove()
        title, hint = STEPS[index]
        self.step_var.set(f"{index + 1} of {len(STEPS)} · {title}")
        self.step_hint_var.set(hint)
        self.back_button.configure(state="normal" if index > 0 else "disabled")
        self.next_button.configure(
            state="normal" if index < len(self.pages) - 1 else "disabled"
        )
        # the footer is packed; re-show Back / Next / Finish in their order
        self._pack_wizard_nav()
        if index == 2:
            self._refresh_representative()
            # show the chosen sample's chromatograms as soon as the page opens,
            # not only after stepping forward to Define Components
            self._ensure_channels()
        elif index == 3:
            self._ensure_channels()
            self._refresh_components()
        elif index == 4:
            self._ensure_channels()
            self._refresh_integration()
            # walking to this page already loads the first component, so the
            # the user can tune it without pressing Reload first
            self._open_analyte_in_chart(quiet=True)
        self._update_count()

    def _step(self, delta):
        target = self._page + delta
        if target < 0 or target >= len(self.pages):
            return
        if delta > 0 and not self._validate_page(self._page):
            return
        self._show_page(target)

    def _validate_page(self, index) -> bool:
        if index == 0:
            if not self._selected_samples():
                messagebox.showwarning(
                    "No samples",
                    "Select at least one sample for the results table.",
                    parent=self.top,
                )
                return False
        elif index == 1:
            if not self.name_var.get().strip():
                messagebox.showwarning(
                    "No method name", "Type a method name.", parent=self.top
                )
                self.name_entry.focus_set()
                return False
        elif index == 2:
            if self._representative_path() is None:
                messagebox.showwarning(
                    "No representative sample",
                    "Choose the sample the method is tuned on.",
                    parent=self.top,
                )
                return False
        elif index == 3:
            if not self.method.analytes:
                messagebox.showwarning(
                    "No components",
                    "Add at least one chromatogram as an analyte.",
                    parent=self.top,
                )
                return False
        return True

    def _update_count(self, event=None):
        samples = len(self._selected_samples())
        analytes = len(self.method.analytes)
        self._total_runs = samples * analytes
        self.job_var.set(
            f"{samples} sample(s) × {analytes} component(s) = {self._total_runs} fit(s)"
        )
        standards = sum(
            1 for marker in self._selected_markers()
            if marker.role == quantitation.ROLE_STANDARD
        )
        if self.method.analytes and standards:
            self.sample_hint.configure(
                text=f"{standards} standard(s) build the calibration curve."
            )
        elif self.method.analytes:
            self.sample_hint.configure(
                text="No standards marked: only areas and ratios are reported."
            )
        else:
            self.sample_hint.configure(text="")
        if self._mode == "wizard":
            self.finish_button.configure(
                state="normal" if self.method.analytes else "disabled"
            )

    def _on_samples_changed(self, event=None):
        self._update_count()
        if self._page >= 2:
            self._refresh_representative()

    # ------------------------------------------------------------------ data
    def _fill_datasets(self):
        values = [
            f"{dataset.label} · {len(dataset.files)} sample(s)"
            for dataset in self.datasets
        ]
        self.dataset_combo.configure(values=values)
        if values:
            self.dataset_combo.current(0)
            self._on_dataset()
            self._set_default_levels()

    def refresh_datasets(self):
        if self._running:
            return
        datasets = raw_conversion.list_converted()

        def signature(items):
            return [
                (dataset.label, tuple(str(path) for path in dataset.files))
                for dataset in items
            ]

        if signature(datasets) == signature(self.datasets):
            return
        current = self.dataset.label if self.dataset is not None else None
        self.datasets = datasets
        if not self.datasets:
            self._show_no_data()
            return
        self._fill_datasets()
        for index, dataset in enumerate(self.datasets):
            if current is not None and dataset.label == current:
                self.dataset_combo.current(index)
                self._on_dataset()
                break

    def _show_no_data(self):
        self.dataset = None
        self._channel_entries = []
        self._channels_for = None
        self.dataset_combo.configure(values=["No converted data in the cache"])
        for child in self.sample_rows_frame.winfo_children():
            child.destroy()
        self._sample_checkbuttons = []
        self._sample_vars = []
        self.channel_list.delete(0, "end")
        self._clear_channel_checks()
        self.representative_combo.configure(values=[])
        self.representative_hint.configure(
            text="Open raw data first (Open data…), then reopen the results table."
        )
        self.sample_hint.configure(
            text="Open raw data first (Open data…), then reopen the results table."
        )
        self.finish_button.configure(state="disabled")

    def _on_dataset(self, event=None):
        if self._running:
            return
        index = self.dataset_combo.current()
        if index < 0 or index >= len(self.datasets):
            return
        self.dataset = self.datasets[index]
        self._channels_for = None
        self._default_all_samples = True
        self._fill_samples()
        self._refresh_representative()

    def _fill_samples(self):
        # switching datasets starts from scratch; refreshing the same one
        # (after a role change, a reload or New Results Table) keeps the boxes
        same_dataset = (
            self.dataset is not None
            and self._sample_dataset == self.dataset.output_dir
        )
        selected = set(self._selected_samples()) if same_dataset else set()
        for child in self.sample_rows_frame.winfo_children():
            child.destroy()
        self._sample_checkbuttons = []
        self._sample_vars = []
        if self.dataset is None:
            self._update_count()
            return
        self._sample_dataset = self.dataset.output_dir
        files = list(self.dataset.files)
        checked = [path in selected for path in files]
        if not same_dataset or (self._default_all_samples and not any(checked)):
            # a new dataset joins the table with every sample checked; an
            # explicit None is kept when a role or the method is reloaded
            checked = [True] * len(files)
        self._default_all_samples = False
        for path, use in zip(files, checked):
            var = tk.IntVar(value=1 if use else 0)
            button = ttk.Checkbutton(
                self.sample_rows_frame,
                text=self._sample_label(path),
                variable=var,
                command=self._on_samples_changed,
            )
            button.grid(
                row=len(self._sample_checkbuttons), column=0,
                sticky="we", padx=2, pady=1,
            )
            button.bind("<MouseWheel>", self._on_sample_wheel)
            button.bind(
                "<Button-3>",
                lambda event, sample=path: self._sample_menu_for(event, sample),
            )
            self._sample_checkbuttons.append(button)
            self._sample_vars.append(var)
        self.sample_rows_frame.update_idletasks()
        self.sample_canvas.configure(scrollregion=self.sample_canvas.bbox("all"))
        self._update_count()

    def _on_sample_wheel(self, event):
        """Scroll the sample checkbox list, not the whole wizard."""
        self.sample_canvas.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    def _sample_label(self, path: Path) -> str:
        marker = self._sample_markers.get(path)
        if marker is None or marker.role == quantitation.ROLE_UNKNOWN:
            return path.name
        role = "Standard" if marker.role == quantitation.ROLE_STANDARD else "QC"
        if marker.level:
            role = f"{role} {marker.level}"
        return f"{path.name}   —   {role}"

    def _selected_samples(self) -> list[Path]:
        if self.dataset is None:
            return []
        return [
            path for path, var in zip(self.dataset.files, self._sample_vars)
            if var.get()
        ]

    def _set_all_samples(self, selected):
        for var in self._sample_vars:
            var.set(1 if selected else 0)
        self._on_samples_changed()

    # ---------------------------------------------------- representative sample
    def _refresh_representative(self):
        selected = list(self._selected_samples())
        labels = [self._sample_label(path) for path in selected]
        self.representative_combo.configure(values=labels)
        current = self._representative_path()
        if current in selected:
            self.representative_combo.current(selected.index(current))
        elif selected:
            recommended = self._recommended_sample(selected)
            self.representative_combo.current(selected.index(recommended))

    def _recommended_sample(self, paths):
        """A non-unknown standard or QC with a level, else the first sample."""
        for wanted in (quantitation.ROLE_STANDARD, quantitation.ROLE_QC):
            for path in paths:
                marker = self._sample_markers.get(path)
                if marker is not None and marker.role == wanted:
                    return path
        return paths[0]

    def _representative_path(self) -> Path | None:
        selected = self._selected_samples()
        index = self.representative_combo.current()
        if 0 <= index < len(selected):
            return selected[index]
        return self._channel_sample if self._channel_sample in selected else None

    def _on_representative(self, event=None):
        path = self._representative_path()
        if path is None:
            return
        self._channel_sample = path
        self._channels_for = None
        if self._page >= 2:
            self._ensure_channels()

    def _ensure_channels(self):
        path = self._representative_path()
        if path is None:
            return
        if self._channels_for == path and self._channel_entries:
            return
        self.top.configure(cursor="watch")
        self.representative_hint.configure(text=f"Reading {path.name}…")
        self.top.update_idletasks()
        try:
            entries = self._trace_cache.get(path)
            if entries is None:
                entries = peak_analysis.list_mzml_traces(str(path))
                self._trace_cache[path] = entries
        except Exception as err:
            self.representative_hint.configure(
                text=f"Could not read {path.name}: {err}"
            )
            self.top.configure(cursor="")
            return
        self._channel_sample = path
        self._channels_for = path
        self._opened_integration = None
        self._channel_entries = list(entries)
        # page 3 lists the transitions for inspection; page 4 gives every
        # transition its own checkbox for adding it as a component
        self.channel_list.delete(0, "end")
        for label, _index in entries:
            self.channel_list.insert("end", label)
        if self.channel_list.size():
            self.channel_list.selection_set(0)
        self._fill_channel_checks(entries)
        # a component stores its channel label; keep it in step with the
        # representative sample that is selected now
        self._relabel_channels(entries)
        self.representative_hint.configure(
            text=f"{len(entries)} chromatogram(s) in {path.name}."
        )
        self.component_hint.configure(
            text=f"{len(entries)} chromatogram(s). Tick the ones to add."
        )
        self.top.configure(cursor="")
        self._refresh_components()

    def _fill_channel_checks(self, entries):
        """One unchecked checkbox per transition of the representative sample."""
        for child in self.analyte_channel_rows_frame.winfo_children():
            child.destroy()
        self._channel_checkbuttons = []
        self._channel_vars = []
        for label, _index in entries:
            var = tk.IntVar(value=0)
            button = ttk.Checkbutton(
                self.analyte_channel_rows_frame, text=label, variable=var
            )
            button.grid(
                row=len(self._channel_checkbuttons), column=0,
                sticky="we", padx=2, pady=1,
            )
            button.bind("<MouseWheel>", self._on_channel_wheel)
            self._channel_checkbuttons.append(button)
            self._channel_vars.append(var)
        self.analyte_channel_rows_frame.update_idletasks()
        self.analyte_channel_canvas.configure(
            scrollregion=self.analyte_channel_canvas.bbox("all")
        )

    def _clear_channel_checks(self):
        for child in self.analyte_channel_rows_frame.winfo_children():
            child.destroy()
        self._channel_checkbuttons = []
        self._channel_vars = []

    def _on_channel_wheel(self, event):
        """Scroll the transition list, not the whole wizard."""
        self.analyte_channel_canvas.yview_scroll(
            int(-event.delta / 120), "units"
        )
        return "break"

    def _set_all_channels(self, selected):
        for var in self._channel_vars:
            var.set(1 if selected else 0)

    def _checked_channel_entries(self):
        return [
            entry for entry, var in zip(self._channel_entries, self._channel_vars)
            if var.get()
        ]

    def _relabel_channels(self, entries):
        """
        Point every stored component channel at this sample's labels.

        The trace index identifies the chromatogram; the label is what the
        tables display.  When the representative sample changes (or a compound
        table is uploaded), the same index can carry a different label, and the
        Define Components table should show the current one.
        """
        labels_by_index = {index: label for label, index in entries}
        for analyte in self.method.analytes:
            for attribute in ("channel", "internal_standard"):
                channel = getattr(analyte, attribute)
                if channel is None:
                    continue
                label = labels_by_index.get(channel.index)
                if label is not None and label != channel.label:
                    setattr(
                        analyte, attribute,
                        quantitation.ChannelRef(label, channel.index),
                    )

    def compound_names_changed(self):
        """Re-read channel labels after the compound-name table changed."""
        self._trace_cache.clear()
        self._channels_for = None
        if self._page >= 2:
            self._ensure_channels()

    # ------------------------------------------------------------- components
    def _add_channels(self):
        if self._running:
            return
        checked = self._checked_channel_entries()
        if not checked:
            return
        # the trace index identifies a channel even when the label changes
        # after a compound table is uploaded
        existing = {analyte.channel.index for analyte in self.method.analytes}
        added = 0
        for label, trace_index in checked:
            channel = quantitation.ChannelRef(label, trace_index)
            if trace_index in existing:
                continue
            # with a compound table uploaded the component is named after its
            # compound ("E2", not "E2 (Q1 271 > Q3 182.65)"); without one the
            # label is kept as it came from the vendor.  The channel still
            # stores the full label so the right trace is re-read.
            base = peak_analysis.component_name(label)
            self.method.analytes.append(
                quantitation.Analyte(name=base, channel=channel)
            )
            existing.add(trace_index)
            # when a compound appears more than once, every copy is numbered:
            # E1 (1), E1 (2), E1 (3), not E1, E1 (2), E1 (3)
            self._renumber_duplicates(base)
            added += 1
        self._refresh_components()
        self._update_count()
        if added:
            self.status_var.set(f"Added {added} component(s).")

    def _renumber_duplicates(self, base):
        """Number every component that shares ``base`` as (1), (2), …"""
        group = []
        prefix = base + " ("
        for analyte in self.method.analytes:
            name = analyte.name
            if name == base:
                group.append(analyte)
            elif name.startswith(prefix) and name.endswith(")"):
                middle = name[len(prefix):-1]
                if middle.isdigit():
                    group.append(analyte)
        if len(group) < 2:
            return
        for position, analyte in enumerate(group, start=1):
            analyte.name = f"{base} ({position})"

    def _renumber_all_duplicates(self):
        """Normalise old-style names such as E1 and E1 (2) on method load."""
        for analyte in self.method.analytes:
            analyte.name = (
                analyte.name.replace("（", "(").replace("）", ")")
            )
        names = {analyte.name for analyte in self.method.analytes}
        bases = set()
        for name in names:
            if name.endswith(")") and " (" in name:
                head, _sep, tail = name.rpartition(" (")
                if tail[:-1].isdigit() and head in names:
                    bases.add(head)
        for base in bases:
            self._renumber_duplicates(base)

    def _refresh_components(self):
        self.analyte_tree.delete(*self.analyte_tree.get_children())
        for analyte in self.method.analytes:
            self.analyte_tree.insert(
                "", "end",
                values=(
                    analyte.name,
                    analyte.channel.label,
                    analyte.internal_standard.label if analyte.internal_standard else "—",
                ),
            )
        self._update_buttons()
        self._refresh_integration()
        if self.method.analytes:
            self.component_hint.configure(
                text="Press Next, then tune each component in the chart."
            )
        else:
            self.component_hint.configure(
                text="No components yet. Tick one or more transitions above."
            )

    def _update_buttons(self, event=None):
        selected = self.analyte_tree.selection()
        enabled = bool(selected) and not self._running
        self.remove_button.configure(state="normal" if enabled else "disabled")
        self.edit_button.configure(
            state="normal" if enabled and len(selected) == 1 else "disabled"
        )
        component = self._selected_integration_component()
        tune_state = "normal" if component is not None and not self._running else "disabled"
        for button in (self.open_chart_button, self.use_chart_button):
            button.configure(state=tune_state)
        names = list(self.integration_combo.cget("values"))
        position = self.integration_combo.current()
        can_step = component is not None and not self._running
        self.integration_prev_button.configure(
            state="normal" if can_step and position > 0 else "disabled"
        )
        self.integration_next_button.configure(
            state="normal" if can_step and 0 <= position < len(names) - 1
            else "disabled"
        )
        self.component_window_var.set(
            f"Window: {component.window} · Fit: "
            f"{'own settings' if component.settings is not None else 'method defaults'}"
            if component is not None else ""
        )

    def _selected_analyte_indices(self):
        """Indexes of all selected component rows, highest first for deletion."""
        indices = {
            self.analyte_tree.index(iid)
            for iid in self.analyte_tree.selection()
        }
        return sorted((index for index in indices if index >= 0), reverse=True)

    def _selected_analyte_index(self):
        indices = self._selected_analyte_indices()
        return indices[0] if len(indices) == 1 else None

    def _edit_selected(self):
        if self._running:
            return
        index = self._selected_analyte_index()
        if index is None:
            return
        self._edit_analyte(index)

    def _remove_selected(self):
        if self._running:
            return
        indices = self._selected_analyte_indices()
        if not indices:
            return
        for index in indices:
            del self.method.analytes[index]
        self._refresh_components()
        self._update_count()

    # ------------------------------------------------------------ integration
    def _refresh_integration(self):
        names = [analyte.name for analyte in self.method.analytes]
        current = self.integration_combo.get()
        self.integration_combo.configure(values=names)
        if names:
            index = names.index(current) if current in names else 0
            self.integration_combo.current(index)
        else:
            self.integration_combo.set("")
        self._update_buttons()

    def _on_integration_component(self, event=None):
        self._update_buttons()
        if not self._running:
            # selecting a component is enough: load and fit it automatically
            self._open_analyte_in_chart(quiet=True)

    def _step_integration(self, delta):
        """Move to the previous/next component and open it in the chart."""
        names = list(self.integration_combo.cget("values"))
        if not names:
            return
        index = self.integration_combo.current()
        if index < 0:
            index = 0
        target = max(0, min(len(names) - 1, index + delta))
        if target == index:
            return
        self.integration_combo.current(target)
        self._on_integration_component()

    def _selected_integration_component(self):
        name = self.integration_combo.get()
        if not name:
            return None
        return self.method.analyte_named(name)

    def _component_index(self, name) -> int | None:
        for index, analyte in enumerate(self.method.analytes):
            if analyte.name == name:
                return index
        return None

    def _open_analyte_in_chart(self, force=False, quiet=False):
        """
        Load the selected component's channel from the representative sample
        into the chart, using its own settings or the method defaults.

        ``force`` reloads even when the chart already shows the component;
        ``quiet`` keeps invalid method fields from opening a dialog during the
        automatic load that happens when the component changes.
        """
        if self._running:
            return
        analyte = self._selected_integration_component()
        if analyte is None:
            return
        sample = self._representative_path()
        if sample is None:
            return
        if not force and self._opened_integration == analyte.name:
            try:
                wanted = (Path(sample).resolve(), analyte.channel.index)
            except OSError:
                wanted = (Path(sample), analyte.channel.index)
            if self.app.chart_source() == wanted:
                return
        fallback = self._read_settings(show_errors=not quiet)
        if fallback is None:
            return
        settings = quantitation.analyte_settings(
            analyte, self.method, default=fallback
        )
        task = batch.BatchTask(
            path=sample,
            trace_index=analyte.channel.index,
            trace_label=analyte.channel.label,
            sample=sample.stem,
            compound=analyte.name,
        )
        if not self.app.load_batch_task(task, settings, select_row=False):
            self.status_var.set(f"Could not load {analyte.name} into the chart.")
            return
        self._opened_integration = analyte.name
        self.status_var.set(
            f"Opened {analyte.name} on {sample.name}. Adjust the window and "
            "fit, then press Use chart settings."
        )

    def _use_chart_settings(self):
        """Store the chart's current integration settings on the component."""
        if self._running:
            return
        analyte = self._selected_integration_component()
        if analyte is None:
            return
        sample = self._representative_path()
        if sample is None:
            return
        try:
            wanted = (Path(sample).resolve(), analyte.channel.index)
        except OSError:
            wanted = (sample, analyte.channel.index)
        if self.app.chart_source() != wanted:
            messagebox.showinfo(
                "Open the component first",
                "Press Reload, adjust the window, thresholds and fit "
                "on the representative sample, then take its settings.",
                parent=self.top,
            )
            return
        if getattr(self.app, "peak_times", None) is None:
            messagebox.showinfo(
                "No peaks yet",
                "Adjust the window and press Fit peaks before taking the "
                "settings.",
                parent=self.top,
            )
            return
        snapshot = self.app.chart_settings()
        if snapshot is None:
            return
        index = self._component_index(analyte.name)
        if index is None:
            return
        self.method.analytes[index] = replace(
            analyte,
            start=snapshot.start,
            end=snapshot.end,
            settings=snapshot,
        )
        self._refresh_components()
        stored = self.method.analytes[index]
        self.status_var.set(
            f"{stored.name} now uses its own integration settings "
            f"({stored.window}) on every sample."
        )
        self._update_count()

    # -------------------------------------------------------- analyte editor
    def _edit_analyte(self, index: int):
        analyte = self.method.analytes[index]
        dialog = tk.Toplevel(self.top)
        dialog.title(f"Component “{analyte.name}”")
        dialog.transient(self.top)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=16)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)

        name_var = tk.StringVar(value=analyte.name)
        ttk.Label(body, text="Name").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(body, textvariable=name_var, width=42).grid(
            row=0, column=1, columnspan=3, sticky="we", pady=4
        )

        ttk.Label(body, text="Channel").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Label(body, text=analyte.channel.label).grid(
            row=1, column=1, columnspan=3, sticky="w", pady=4
        )

        channel_labels = [label for label, _index in self._channel_entries]
        is_labels = ["None"] + channel_labels
        if (
            analyte.internal_standard is not None
            and analyte.internal_standard.label not in channel_labels
        ):
            is_labels.append(analyte.internal_standard.label)
        ttk.Label(body, text="Internal standard").grid(
            row=2, column=0, sticky="w", pady=4
        )
        is_var = tk.StringVar(
            value=analyte.internal_standard.label if analyte.internal_standard else "None"
        )
        is_combo = ttk.Combobox(
            body, textvariable=is_var, values=is_labels, state="readonly", width=39
        )
        is_combo.grid(row=2, column=1, columnspan=3, sticky="we", pady=4)

        def number_field(row, column, label, value):
            var = tk.StringVar(value="" if value is None else f"{value:g}")
            ttk.Label(body, text=label).grid(
                row=row, column=column, sticky="w", padx=(0, 5), pady=4
            )
            entry = ttk.Entry(body, textvariable=var, width=10)
            entry.grid(row=row, column=column + 1, sticky="w", padx=(0, 14), pady=4)
            return var

        ttk.Label(body, text="Analyte RT window (min)").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(10, 0)
        )
        start_var = number_field(4, 0, "Start", analyte.start)
        end_var = number_field(4, 2, "End", analyte.end)

        ttk.Label(body, text="Internal-standard window (min)").grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(10, 0)
        )
        is_start_var = number_field(6, 0, "Start", analyte.is_start)
        is_end_var = number_field(6, 2, "End", analyte.is_end)

        own_row = ttk.Frame(body)
        own_row.grid(row=7, column=0, columnspan=4, sticky="we", pady=(12, 0))
        own_state = tk.BooleanVar(value=analyte.settings is not None)
        own_text = tk.StringVar()

        def describe_own():
            own_text.set(
                "Integration: this component's own settings, taken from the chart."
                if own_state.get()
                else "Integration: the method defaults on the previous page."
            )

        describe_own()
        ttk.Label(
            own_row, textvariable=own_text, style="Hint.TLabel", wraplength=340
        ).pack(side="left")
        if analyte.settings is not None:
            def clear_own():
                own_state.set(False)
                describe_own()

            ttk.Button(own_row, text="Clear", width=6, command=clear_own).pack(
                side="left", padx=(6, 0)
            )

        ttk.Label(
            body,
            text="Blank window fields mean the whole trace. The largest fitted "
                 "peak in the window is quantified. Tune the component in the "
                 "chart, then press Use chart settings to keep its detection "
                 "and fit parameters for every sample.",
            style="Hint.TLabel", wraplength=430,
        ).grid(row=8, column=0, columnspan=4, sticky="w", pady=(10, 0))

        error_var = tk.StringVar()
        ttk.Label(body, textvariable=error_var, foreground="#b3261e").grid(
            row=9, column=0, columnspan=4, sticky="w", pady=(6, 0)
        )

        buttons = ttk.Frame(body)
        buttons.grid(row=10, column=0, columnspan=4, sticky="e", pady=(12, 0))

        def read_window(start, end, label):
            values = []
            for var, name in ((start, "Start"), (end, "End")):
                raw = var.get().strip().replace(",", ".")
                if not raw:
                    values.append(None)
                    continue
                try:
                    value = float(raw)
                except ValueError:
                    raise ValueError(f"{label} {name} has to be a number or blank.")
                if not math.isfinite(value):
                    raise ValueError(f"{label} {name} has to be a finite number.")
                values.append(value)
            if values[0] is not None and values[1] is not None and values[1] <= values[0]:
                raise ValueError(f"{label}: End has to be after Start.")
            return values

        def save():
            try:
                start, end = read_window(start_var, end_var, "Analyte window")
                is_start, is_end = read_window(
                    is_start_var, is_end_var, "Internal-standard window"
                )
            except ValueError as err:
                error_var.set(str(err))
                return
            new_name = name_var.get().strip() or analyte.name
            if any(
                other.name == new_name
                for position, other in enumerate(self.method.analytes)
                if position != index
            ):
                error_var.set("Another component already uses this name.")
                return
            is_channel = None
            if is_var.get() != "None":
                is_channel = next(
                    (
                        quantitation.ChannelRef(label, trace_index)
                        for label, trace_index in self._channel_entries
                        if label == is_var.get()
                    ),
                    None,
                )
                if is_channel is None and analyte.internal_standard is not None:
                    is_channel = analyte.internal_standard
            self.method.analytes[index] = replace(
                analyte,
                name=new_name,
                internal_standard=is_channel,
                start=start, end=end,
                is_start=is_start if is_channel else None,
                is_end=is_end if is_channel else None,
                settings=analyte.settings if own_state.get() else None,
            )
            dialog.destroy()
            self._renumber_all_duplicates()
            self._refresh_components()
            self.analyte_tree.selection_set(self.analyte_tree.get_children()[index])

        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(
            side="right", padx=(0, 8)
        )
        dialog.wait_window()

    # --------------------------------------------------------------- samples
    def _sample_menu_for(self, event, path):
        """Right-click one row: mark that sample without touching the checks."""
        if self._running:
            return
        menu = tk.Menu(self.top, tearoff=False)
        menu.add_command(
            label="Standard…", command=lambda: self._mark_standard([path])
        )
        menu.add_command(
            label="Unknown",
            command=lambda: self._mark(quantitation.ROLE_UNKNOWN, [path]),
        )
        menu.add_command(label="QC…", command=lambda: self._mark_qc([path]))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _assign_role(self, paths, role: str, level: str = ""):
        """Give the selected samples one role and (for standards/QCs) a level."""
        for path in paths:
            marker = self._sample_markers.get(path) or quantitation.MethodSample(path)
            marker.role = role
            marker.level = "" if role == quantitation.ROLE_UNKNOWN else level
            self._sample_markers[path] = marker
        self._fill_samples()
        self._refresh_representative()

    def _mark(self, role: str, paths=None):
        if self._running:
            return
        paths = self._selected_samples() if paths is None else list(paths)
        if not paths:
            return
        self._assign_role(paths, role)
        self.status_var.set(f"Marked {len(paths)} sample(s) as {role}.")

    def _mark_qc(self, paths=None):
        """Mark samples as QC and optionally give them a concentration level."""
        if self._running:
            return
        paths = self._selected_samples() if paths is None else list(paths)
        if not paths:
            return
        if not self.method.levels:
            self._assign_role(paths, quantitation.ROLE_QC)
            self.status_var.set(f"Marked {len(paths)} sample(s) as QC.")
            return
        dialog = tk.Toplevel(self.top)
        dialog.title("QC level")
        dialog.transient(self.top)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=16)
        body.grid(row=0, column=0, sticky="nsew")

        level_names = [level.name for level in self.method.levels]
        current = ""
        for path in paths:
            marker = self._sample_markers.get(path)
            if marker is not None and marker.level in level_names:
                current = marker.level
                break
        no_level = "(no level)"
        level_var = tk.StringVar(value=current or no_level)
        ttk.Label(
            body, text=f"Concentration level for {len(paths)} QC sample(s)"
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        combo = ttk.Combobox(
            body, textvariable=level_var, values=[no_level] + level_names,
            state="readonly", width=18,
        )
        combo.grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Label(
            body,
            text="   ".join(
                f"{level.name}: {level.concentration:g}" for level in self.method.levels
            ),
            style="Hint.TLabel",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(
            body,
            text="A QC level lets the point appear on the calibration chart "
                 "and adds accuracy (%RE) to the statistics.",
            style="Hint.TLabel", wraplength=360, justify="left",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

        def save():
            chosen = level_var.get()
            level = "" if chosen == no_level else chosen
            self._assign_role(paths, quantitation.ROLE_QC, level)
            if level:
                self.status_var.set(
                    f"Marked {len(paths)} sample(s) as QC {level}."
                )
            else:
                self.status_var.set(f"Marked {len(paths)} sample(s) as QC.")
            dialog.destroy()

        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(
            side="right", padx=(0, 8)
        )
        dialog.wait_window()

    def _mark_standard(self, paths=None):
        if self._running:
            return
        paths = self._selected_samples() if paths is None else list(paths)
        if not paths:
            return
        if not self.method.levels:
            messagebox.showinfo(
                "No levels yet",
                "Add standard levels with the Levels… button first.",
                parent=self.top,
            )
            return
        dialog = tk.Toplevel(self.top)
        dialog.title("Standard level")
        dialog.transient(self.top)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=16)
        body.grid(row=0, column=0, sticky="nsew")
        current = None
        for path in paths:
            marker = self._sample_markers.get(path)
            if marker is not None and marker.level:
                current = marker.level
                break
        level_names = [level.name for level in self.method.levels]
        level_var = tk.StringVar(value=current or level_names[0])
        ttk.Label(body, text=f"Concentration level for {len(paths)} sample(s)").grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        combo = ttk.Combobox(
            body, textvariable=level_var, values=level_names, state="readonly", width=18
        )
        combo.grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Label(
            body,
            text="   ".join(
                f"{level.name}: {level.concentration:g}" for level in self.method.levels
            ),
            style="Hint.TLabel",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        def save():
            level = level_var.get()
            self._assign_role(paths, quantitation.ROLE_STANDARD, level)
            dialog.destroy()
            self.status_var.set(f"Marked {len(paths)} sample(s) as standard {level}.")

        buttons = ttk.Frame(body)
        buttons.grid(row=3, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(
            side="right", padx=(0, 8)
        )
        dialog.wait_window()

    def _set_default_levels(self):
        if self.method.levels:
            return
        # nine calibration levels, plus the four QC concentrations used to
        # mark QC samples; they are a starting point and can be renamed or
        # re-valued under Levels…
        values = (10.0, 6.0, 4.0, 2.0, 0.5, 0.2, 0.1, 0.05, 0.02)
        self.method.levels = [
            quantitation.Level(f"L{position}", value)
            for position, value in enumerate(values, start=1)
        ]
        self.method.levels += [
            quantitation.Level("LLQC", 0.02),
            quantitation.Level("LQC", 0.15),
            quantitation.Level("MQC", 1.0),
            quantitation.Level("HQC", 5.0),
        ]

    def _edit_levels(self):
        if self._running:
            return
        dialog = tk.Toplevel(self.top)
        dialog.title("Standard levels")
        dialog.transient(self.top)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=16)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        ttk.Label(
            body,
            text="Concentrations are shared by every component; the unit is set "
                 "on the method page.",
            style="Hint.TLabel",
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))

        table = ttk.Frame(body)
        table.grid(row=1, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        tree = GridTable(
            table, columns=("name", "conc"), show="headings", height=7,
            selectmode="browse",
        )
        tree.heading("name", text="Level")
        tree.heading("conc", text="Concentration")
        tree.column("name", width=140, anchor="w")
        tree.column("conc", width=140, anchor="e")
        scroll = ttk.Scrollbar(table, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        for level in self.method.levels:
            tree.insert("", "end", values=(level.name, f"{level.concentration:g}"))

        add_row = ttk.Frame(body)
        add_row.grid(row=2, column=0, sticky="we", pady=(8, 0))
        name_var = tk.StringVar(value=f"L{len(self.method.levels) + 1}")
        conc_var = tk.StringVar(value="")
        ttk.Label(add_row, text="Level").grid(row=0, column=0, sticky="w")
        ttk.Entry(add_row, textvariable=name_var, width=10).grid(
            row=0, column=1, padx=(5, 10)
        )
        ttk.Label(add_row, text="Concentration").grid(row=0, column=2, sticky="w")
        ttk.Entry(add_row, textvariable=conc_var, width=10).grid(
            row=0, column=3, padx=(5, 0)
        )

        error_var = tk.StringVar()
        ttk.Label(body, textvariable=error_var, foreground="#b3261e").grid(
            row=3, column=0, sticky="w", pady=(6, 0)
        )

        def values_from_tree():
            levels = []
            for item in tree.get_children():
                name, concentration = tree.item(item, "values")
                try:
                    levels.append((str(name), float(concentration)))
                except ValueError:
                    continue
            return levels

        def add():
            name = name_var.get().strip()
            try:
                concentration = float(conc_var.get().strip().replace(",", "."))
            except ValueError:
                error_var.set("The concentration has to be a number.")
                return
            if not name:
                error_var.set("The level needs a name.")
                return
            if not math.isfinite(concentration):
                error_var.set("The concentration has to be a finite number.")
                return
            tree.insert("", "end", values=(name, f"{concentration:g}"))
            name_var.set(f"L{len(tree.get_children()) + 1}")
            conc_var.set("")
            error_var.set("")

        def update():
            selection = tree.selection()
            if not selection:
                error_var.set("Select a level to update.")
                return
            name = name_var.get().strip()
            try:
                concentration = float(conc_var.get().strip().replace(",", "."))
            except ValueError:
                error_var.set("The concentration has to be a number.")
                return
            if not name:
                error_var.set("The level needs a name.")
                return
            if not math.isfinite(concentration):
                error_var.set("The concentration has to be a finite number.")
                return
            tree.item(selection[0], values=(name, f"{concentration:g}"))
            error_var.set("")

        def fill_from_selection(event=None):
            selection = tree.selection()
            if selection:
                name, concentration = tree.item(selection[0], "values")
                name_var.set(name)
                conc_var.set(concentration)

        tree.bind("<<TreeviewSelect>>", fill_from_selection)

        def remove():
            selection = tree.selection()
            for item in selection:
                tree.delete(item)

        def save():
            levels = []
            seen = set()
            for name, concentration in values_from_tree():
                if name in seen:
                    error_var.set(f"Level “{name}” is listed twice.")
                    return
                seen.add(name)
                levels.append(quantitation.Level(name, concentration))
            if not levels:
                error_var.set("Add at least one level.")
                return
            self.method.levels = levels
            valid = {level.name for level in levels}
            for marker in self._sample_markers.values():
                if (
                    marker.role == quantitation.ROLE_STANDARD
                    and marker.level not in valid
                ):
                    marker.level = ""
            dialog.destroy()
            self._fill_samples()
            self.status_var.set(f"{len(levels)} standard level(s).")

        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, sticky="we", pady=(10, 0))
        ttk.Button(buttons, text="Remove selected", command=remove).pack(side="left")
        ttk.Button(buttons, text="Add", command=add).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Update selected", command=update).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(
            side="right", padx=(0, 8)
        )
        dialog.wait_window()

    # ---------------------------------------------------------------- method
    def _optional_number(self, var, label, *, integer=False):
        raw = str(var.get()).strip().replace(",", ".")
        if not raw or raw.lower() == "auto":
            return None
        try:
            value = float(raw)
        except ValueError as err:
            raise ValueError(f"{label} has to be a number or blank.") from err
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{label} has to be a number above zero.")
        if integer and value != int(value):
            raise ValueError(f"{label} has to be a whole number.")
        return int(value) if integer else value

    def _read_settings(self, show_errors=True):
        try:
            smoothing = self._optional_number(self.smooth_var, "Smoothing", integer=True)
            raw_lambda = str(self.lambda_var.get()).strip().replace(",", ".")
            if not raw_lambda or raw_lambda.lower() == "auto":
                lamba = 1e10
            else:
                try:
                    lamba = float(raw_lambda)
                except ValueError as err:
                    raise ValueError("Baseline λ has to be a number or auto.") from err
                if not math.isfinite(lamba) or lamba <= 0:
                    raise ValueError("Baseline λ has to be a number above zero.")
            prominence = self._optional_number(self.prom_var, "Prominence (%)")
            height = self._optional_number(self.height_var, "Height (%)")
        except ValueError as err:
            if show_errors:
                messagebox.showerror(
                    "Invalid method settings", str(err), parent=self.top
                )
            return None
        return batch.BatchSettings(
            start=None, end=None, smoothing=smoothing, lamba=lamba,
            prominence_percent=1.0 if prominence is None else prominence,
            height_percent=30.0 if height is None else height,
            fronted=bool(self.fronted_var.get() == -1),
            single_peak=bool(self.single_peak_var.get()),
        )

    def _build_method(self) -> quantitation.QuantMethod | None:
        settings = self._read_settings()
        if settings is None:
            return None
        # advanced fields the dock does not show (a method-wide window and
        # sigma/gamma overrides) are kept when they came from a method file
        settings = replace(
            settings,
            **{
                key: getattr(self.method.settings, key)
                for key in (
                    "start", "end", "variation", "sigma_min", "sigma_max",
                    "sigma_center", "gamma_min", "gamma_max", "gamma_center",
                )
            },
        )
        if not self.method.analytes:
            messagebox.showwarning(
                "No components",
                "Add at least one chromatogram as an analyte.", parent=self.top
            )
            return None
        mode = quantitation.CURVE_MODES[max(0, self.curve_combo.current())]
        weight = quantitation.WEIGHTS[max(0, self.weight_combo.current())]
        self.method.settings = settings
        self.method.name = self.name_var.get().strip() or "Method"
        self.method.unit = self.unit_var.get().strip() or "ng/mL"
        self.method.calibration = quantitation.Calibration(mode=mode, weight=weight)
        # every selected sample travels with the method file, so reopening the
        # method restores which samples were standards, QCs and unknowns
        self.method.samples = [
            self._sample_markers.get(path) or quantitation.MethodSample(path)
            for path in self._selected_samples()
        ]
        return self.method

    def _save_method(self) -> bool:
        method = self._build_method()
        if method is None:
            return False
        path = filedialog.asksaveasfilename(
            parent=self.top,
            title="Save quantitation method",
            defaultextension=".json",
            initialfile=f"{method.name}.json",
            filetypes=[("Peak Layer eXtractor method", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return False
        try:
            method.save(path)
        except OSError as err:
            messagebox.showerror("Could not save", str(err), parent=self.top)
            return False
        self.method_hint.configure(text=f"Saved {Path(path).name}.")
        return True

    def _load_method(self):
        path = filedialog.askopenfilename(
            parent=self.top,
            title="Import quantitation method",
            filetypes=[("Peak Layer eXtractor method", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            method = quantitation.QuantMethod.load(path)
        except (OSError, ValueError) as err:
            messagebox.showerror("Could not load", str(err), parent=self.top)
            return

        self.method = method
        if not method.levels:
            self._set_default_levels()

        settings = method.settings
        self.smooth_var.set("auto" if settings.smoothing is None else str(settings.smoothing))
        self.lambda_var.set(f"{settings.lamba:g}")
        self.prom_var.set(f"{settings.prominence_percent:g}")
        self.height_var.set(f"{settings.height_percent:g}")
        self.fronted_var.set(-1 if settings.fronted else 1)
        self.single_peak_var.set(1 if settings.single_peak else 0)
        self.name_var.set(method.name)
        self.unit_var.set(method.unit)
        self.curve_combo.current(
            quantitation.CURVE_MODES.index(method.calibration.mode)
            if method.calibration.mode in quantitation.CURVE_MODES else 0
        )
        self.weight_combo.current(
            quantitation.WEIGHTS.index(method.calibration.weight)
            if method.calibration.weight in quantitation.WEIGHTS else 1
        )

        self._sample_markers = {}
        for sample in method.samples:
            self._sample_markers[Path(sample.path)] = sample
        self._method_source.set("existing")
        self._update_method_page()
        self._fill_samples()
        self._refresh_representative()
        self._renumber_all_duplicates()
        self._refresh_components()
        self._update_count()
        # the previous run belongs to the previous method
        self.app.set_quant_running(False)
        self.app.clear_quant_results(
            f"Loaded {Path(path).name}. Press Finish to create the results table."
        )
        self.app.hide_quant_results()
        self.method_hint.configure(text=f"Loaded {Path(path).name}.")
        self.status_var.set(f"Imported {Path(path).name}.")

    def _update_method_page(self):
        existing = self._method_source.get() == "existing"
        self.load_button.configure(
            state="normal" if existing and not self._running else "disabled"
        )

    # ------------------------------------------------------------------- run
    def _selected_markers(self) -> list[quantitation.MethodSample]:
        if self._batch_markers:
            return list(self._batch_markers)
        markers = []
        for path in self._selected_samples():
            marker = self._sample_markers.get(path)
            if marker is None:
                marker = quantitation.MethodSample(path)
            markers.append(marker)
        return markers

    def _finish(self):
        """Finish the wizard: build the method, integrate, create the table."""
        if self._running:
            return
        for index in range(self._page + 1):
            if not self._validate_page(index):
                self._show_page(index)
                return
        method = self._build_method()
        if method is None:
            return
        markers = [
            self._sample_markers.get(path) or quantitation.MethodSample(path)
            for path in self._selected_samples()
        ]
        if not markers:
            messagebox.showwarning(
                "No samples", "Select at least one sample.", parent=self.top
            )
            return
        self._batch_markers = markers
        self.method.samples = list(markers)
        self._mode = "results"
        self._show_results_panel()
        self._run(markers)

    def _show_results_panel(self):
        for frame in self.pages:
            frame.grid_remove()
        self.results_panel.grid()
        self.step_var.set("Results Table")
        self.step_hint_var.set(
            "Integration finished. Review peaks, the curve and statistics below."
        )
        for button in (self.back_button, self.next_button, self.finish_button):
            button.pack_forget()
        self._update_results_summary()

    def _update_results_summary(self):
        method = self.method
        standards = sum(
            1 for marker in method.samples
            if marker.role == quantitation.ROLE_STANDARD
        )
        self.results_summary_var.set(
            f"{method.name} · {len(self._batch_markers)} sample(s) × "
            f"{len(method.analytes)} component(s) · {standards} standard(s)\n"
            f"Fit: {quantitation.CURVE_LABELS.get(method.calibration.mode, method.calibration.mode)}"
            f", weighting {quantitation.WEIGHT_LABELS.get(method.calibration.weight, method.calibration.weight)}"
            f" · unit {method.unit}"
        )

    def _rerun_batch(self):
        if self._running or not self._batch_markers:
            return
        method = self._build_method()
        if method is None:
            return
        self._run(self._batch_markers)

    def _reopen_integration(self):
        if self._running:
            return
        self._show_page(4)

    def _run(self, markers=None):
        if self._running:
            return
        method = self._build_method()
        if method is None:
            return
        markers = list(markers or self._selected_markers())
        if not markers:
            messagebox.showwarning(
                "No samples", "Select at least one sample.", parent=self.top
            )
            return
        runs = len(markers) * len(self.method.analytes)
        if runs > 400 and not messagebox.askyesno(
            "Large run",
            f"This run contains {runs} fits. It may take a while.\n\nContinue?",
            parent=self.top,
        ):
            return

        self._total_runs = runs
        self._completed_rows = 0
        # Finish is what creates the table: only now does the results area
        # appear under the chart
        self.app.show_quant_results()
        self.app.clear_quant_results("Creating the results table…")
        self.app.set_quant_running(True)
        self.app.set_quant_hint("Integrating the samples…")
        self.app.set_status("Creating the results table…")
        # each run gets its own event: clearing a shared one would revive an
        # abandoned worker that is still finishing
        cancel = threading.Event()
        self._cancel = cancel
        self._closing = False
        self._running = True
        # a previous stopped run may still be finishing in the background;
        # drop its leftover messages and give this run a fresh token
        self._stop_poll()
        self._clear_queue()
        self._run_token += 1
        token = self._run_token
        self._set_inputs(False)
        self.progress.grid()
        self.progress.configure(maximum=max(1, runs), value=0)
        self.cancel_button.configure(state="normal")
        self.status_var.set("Integrating every sample…")

        self._worker = threading.Thread(
            target=self._work, args=(markers, method, token, cancel), daemon=True
        )
        self._worker.start()
        self._poll_job = self.top.after(100, self._poll)

    def _work(self, markers, method, token, cancel):
        try:
            quantitation.run_method(
                markers, method,
                on_result=lambda row: self._queue.put(("result", row, token)),
                on_progress=lambda done, total, sample, analyte: self._queue.put(
                    ("progress", done, total, sample, analyte, token)
                ),
                on_calibration=lambda rows, fits: self._queue.put(
                    ("calibration", rows, fits, token)
                ),
                cancel=cancel,
            )
            self._queue.put(("done", cancel.is_set(), len(markers), token))
        except Exception as err:
            if cancel.is_set():
                self._queue.put(("done", True, len(markers), token))
            else:
                self._queue.put(("fatal", str(err), token))

    def _poll(self):
        self._poll_job = None
        if not self.top.winfo_exists():
            return
        while True:
            try:
                message = self._queue.get_nowait()
            except queue.Empty:
                break
            # a stopped worker may still be writing; its messages belong to
            # an older run and must not touch the new table
            if message[-1] != self._run_token:
                continue
            kind = message[0]
            if kind == "progress":
                _kind, done, total, sample, analyte, _token = message
                self.progress.configure(maximum=total, value=done)
                if sample is not None and analyte is not None:
                    self.status_var.set(f"Analysing {sample.name} · {analyte.name}…")
            elif kind == "result":
                self._completed_rows += 1
                self.app.add_quant_result(message[1])
            elif kind == "calibration":
                self.app.apply_quant_calibration(message[1], message[2])
            elif kind == "done":
                _kind, cancelled, samples, _token = message
                self._run_finished(cancelled, samples)
            elif kind == "fatal":
                self._run_finished(True, len(self._batch_markers))
                messagebox.showerror("Method failed", message[1], parent=self.top)

        if self._running:
            self._poll_job = self.top.after(100, self._poll)
        elif self._closing:
            self._destroy()

    def _stop_poll(self):
        """Cancel the pending queue drain, if one is scheduled."""
        if self._poll_job is not None:
            try:
                self.top.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None

    def _clear_queue(self):
        """Discard messages left by a stopped worker."""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _run_finished(self, cancelled: bool, samples: int):
        self._running = False
        self._set_inputs(True)
        self.cancel_button.configure(state="disabled")
        self.progress.grid_remove()
        fitted = sum(1 for row in self.app._quant_results if row.status == "ok")
        if cancelled:
            self.status_var.set(
                f"Cancelled after {self._completed_rows} of {self._total_runs} fit(s)."
            )
        else:
            self.status_var.set(
                f"Finished: {self._completed_rows} row(s), {fitted} quantified · "
                f"{samples} sample(s)."
            )
        self.app.set_quant_running(False)
        self._update_results_summary()
        if not self._closing:
            self.app.finish_quant_run(cancelled)

    def _cancel_run(self):
        """Stop the batch at once; the UI is released immediately.

        The worker thread cannot be killed safely from Tk, so its messages are
        discarded by bumping the run token.  Rows already produced stay in the
        table; the fit in progress is abandoned.
        """
        if not self._running:
            return
        self._cancel.set()
        self._run_token += 1       # ignore anything the worker still sends
        self._stop_poll()
        self._clear_queue()
        self._running = False
        self._set_inputs(True)
        self.cancel_button.configure(state="disabled")
        self.progress.grid_remove()
        self.status_var.set(
            f"Run stopped after {self._completed_rows} of "
            f"{self._total_runs} fit(s)."
        )
        self._update_results_summary()
        self.app.finish_quant_run(True)

    # ---------------------------------------- update method for one component
    def rerun_component(self, analyte_name: str) -> bool:
        """
        Re-integrate one component over the table's samples after its settings
        changed in the chart (MultiQuant: Update Quantitation Method for
        Component).  Returns False when the dock cannot start the job.
        """
        if self._running or self._component_running:
            return False
        if getattr(self.app, "_quant_running", False):
            return False
        analyte = self.method.analyte_named(analyte_name)
        if analyte is None or not self._batch_markers:
            return False
        self._component_running = True
        self._component_cancel.clear()
        self._component_worker = threading.Thread(
            target=self._component_work,
            args=(list(self._batch_markers), self.method, analyte_name),
            daemon=True,
        )
        self._component_worker.start()
        self.top.after(100, self._component_poll)
        self.status_var.set(f"Updating {analyte_name} over every sample…")
        return True

    def _component_work(self, markers, method, analyte_name):
        try:
            rows = quantitation.run_component(
                markers, method, analyte_name, cancel=self._component_cancel
            )
            self._component_queue.put(("rows", analyte_name, rows))
        except Exception as err:
            self._component_queue.put(("error", str(err)))

    def _component_poll(self):
        if not self.top.winfo_exists():
            return
        try:
            kind, *payload = self._component_queue.get_nowait()
        except queue.Empty:
            if self._component_running:
                self.top.after(100, self._component_poll)
            return
        self._component_running = False
        if kind == "rows":
            name, rows = payload
            self.app.apply_component_rows(name, rows)
            self.status_var.set(
                f"Updated {name}: {len(rows)} sample(s) re-integrated."
            )
        else:
            messagebox.showerror("Component update failed", payload[0], parent=self.top)

    # ------------------------------------------------------------------ reset
    def new_results_table(self):
        """File > New Results Table: clear the method and return to page 1."""
        if self._running or self._component_running:
            return
        self._batch_markers = []
        self._sample_markers = {}
        self.method = quantitation.QuantMethod()
        self._set_default_levels()
        self._channel_entries = []
        self._channels_for = None
        self.channel_list.delete(0, "end")
        self._clear_channel_checks()
        self.analyte_tree.delete(*self.analyte_tree.get_children())
        self.name_var.set("Method")
        self.unit_var.set("ng/mL")
        self._method_source.set("new")
        self._update_method_page()
        self.app.clear_quant_results(
            "New results table: select samples, then work through the wizard."
        )
        self.app.hide_quant_results()
        self._default_all_samples = True
        self._fill_samples()
        self._refresh_representative()
        self._refresh_components()
        self._show_page(0)
        self._update_count()

    def _set_inputs(self, enabled: bool):
        widgets = list(
            self._sample_inputs + self._integration_inputs
            + [self.analyte_tree, self.channel_list,
               self.dataset_combo, self.representative_combo,
               self.integration_combo, self.save_button, self.load_button,
               self.edit_button, self.remove_button, self.open_chart_button,
               self.use_chart_button, self.add_button,
               self.samples_all_button, self.samples_none_button,
               self.channels_all_button, self.channels_none_button]
        ) + list(self._sample_checkbuttons) + list(self._channel_checkbuttons)
        for widget in widgets:
            try:
                if isinstance(widget, ttk.Combobox):
                    widget.configure(state="readonly" if enabled else "disabled")
                elif isinstance(widget, (ttk.Treeview, GridTable)):
                    widget.configure(selectmode="browse")
                else:
                    widget.configure(state="normal" if enabled else "disabled")
            except tk.TclError:
                pass
        self._update_buttons()

    # ---------------------------------------------------------------- close
    def _on_close(self):
        if self._running:
            if not messagebox.askyesno(
                "Method running",
                "Stop the current run and hide the method pane?",
                parent=self.top,
            ):
                return
            self._closing = True
            self._cancel.set()
            self.cancel_button.configure(state="disabled")
            self.hide_button.configure(state="disabled")
            self.status_var.set("Stopping after the current fit…")
            return
        self._destroy()

    def _destroy(self):
        if getattr(self.app, "_method_dock", None) is self:
            self.app.close_method()
        else:
            self.top.destroy()
