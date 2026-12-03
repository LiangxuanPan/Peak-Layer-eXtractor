#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A small table widget whose cells are drawn with visible borders.

ttk::Treeview paints rows without grid lines and offers no style option to add
them, so the Results Table and the other tables in the window looked like a
wall of text: following one row across twelve columns was hard.  This table
keeps the subset of the Treeview API the app already uses (headings, columns,
insert/delete, selection, item values, scrollbars) and paints every cell on a
canvas, so each value sits in its own bordered box.

Only the rows on screen are drawn, so a result table with hundreds of samples
still scrolls smoothly.
"""

from __future__ import annotations

import re
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import simpledialog, ttk

# cell padding inside a column, in pixels
CELL_PAD = 6
# inner grid line and outer frame
GRID = "#c9c9c9"
FRAME = "#b3b3b3"
# rows scrolled by one wheel notch
WHEEL_ROWS = 3
# pixels scrolled by one horizontal wheel notch
WHEEL_X = 48


def _color(widget, style, name, option, fallback):
    """Theme colour, with a fallback for themes that leave it unset."""
    value = style.lookup(name, option)
    if not value:
        return fallback
    try:
        widget.winfo_rgb(value)
    except tk.TclError:
        return fallback
    return value


class GridTable(tk.Frame):
    """
    Canvas-backed table with bordered cells.

    The public API mirrors the parts of ``ttk.Treeview`` used by the window:
    ``heading``/``column`` configure it, ``insert``/``delete``/``get_children``
    fill it, ``selection``/``selection_set``/``focus``/``see``/``index`` handle
    the selected row, and ``yview``/``xview`` drive ordinary ttk scrollbars.
    """

    def __init__(self, master=None, *, columns=(), show="headings", height=6,
                 selectmode="browse", filterable=False, sortable=False,
                 numeric_columns=(), **kwargs):
        super().__init__(master, **kwargs)
        self._columns = [str(key) for key in columns]
        self._selectmode = selectmode
        self._height = max(1, int(height or 6))
        self._filterable = bool(filterable)
        self._sortable = bool(sortable)
        self._numeric_columns = {
            str(key) for key in numeric_columns if str(key) in self._columns
        }
        # sorting only changes the visible order; the rows keep their original
        # positions so the selection still maps to the caller's result list
        self._sort_key: str | None = None
        self._sort_reverse = False

        # rows hold the display strings, the ids are Treeview-style item names
        self._rows: list[tuple[str, ...]] = []
        self._ids: list[str] = []
        self._positions: dict[str, int] = {}
        self._next_id = 1
        self._selection: list[str] = []
        self._focus: str | None = None
        # anchor for Shift-click ranges in extended-selection tables
        self._anchor: str | None = None

        # column filters (header click); rows stay in place so selection and
        # index() keep mapping to the caller's data
        self._filters: dict[str, str] = {}
        self._visible: list[int] = []
        self._visible_dirty = True

        # scrolling state: first visible row and horizontal pixel offset
        self._top = 0
        self._xoff = 0

        self._yscroll = None
        self._xscroll = None
        self._redraw_job = None
        # handlers bound to "<Double-Button-1>"; Tk cannot generate that event,
        # so the table recognises the second click itself and calls them
        self._double_callbacks: list = []
        self._last_click: tuple[str, float] | None = None

        self._columns_cfg = {
            key: {
                "width": 80,
                "minwidth": 20,
                "anchor": "w",
                "stretch": True,
            }
            for key in self._columns
        }
        self._headings = {
            key: {"text": key, "anchor": "center"} for key in self._columns
        }

        style = ttk.Style(self)
        self._bg = _color(self, style, "Treeview", "background", "#ffffff")
        self._fg = _color(self, style, "Treeview", "foreground", "#000000")
        self._sel_bg = _color(
            self, style, "Treeview", "selectbackground", "#0078d7"
        )
        self._sel_fg = _color(
            self, style, "Treeview", "selectforeground", "#ffffff"
        )
        self._head_bg = _color(
            self, style, "Treeview.Heading", "background", "#f0f0f0"
        )
        self._head_fg = _color(
            self, style, "Treeview.Heading", "foreground", "#000000"
        )
        self._font = tkfont.nametofont("TkDefaultFont", root=self)
        self._head_font = tkfont.nametofont("TkHeadingFont", root=self)

        self._row_height = max(22, self._font.metrics("linespace") + 8)
        self._head_height = max(24, self._head_font.metrics("linespace") + 10)

        self._canvas = tk.Canvas(
            self,
            background=self._bg,
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=FRAME,
            highlightcolor=FRAME,
            takefocus=1,
        )
        self._canvas.pack(fill="both", expand=True)
        # focus lives on the canvas, so other handlers can tell they are in a
        # table from the focused widget alone
        self._canvas._grid_table = self

        width = sum(cfg["width"] for cfg in self._columns_cfg.values()) + 2
        self._canvas.configure(
            width=width,
            height=self._head_height + self._height * self._row_height + 2,
        )

        self._canvas.bind("<Configure>", self._on_configure)
        self._canvas.bind("<Button-1>", self._on_click)
        self._canvas.bind("<MouseWheel>", self._on_wheel)
        self._canvas.bind("<Shift-MouseWheel>", self._on_shift_wheel)
        self._canvas.bind("<Up>", lambda event: self._step(-1))
        self._canvas.bind("<Down>", lambda event: self._step(1))
        self._canvas.bind(
            "<Prior>", lambda event: self._step(-self._visible_rows())
        )
        self._canvas.bind(
            "<Next>", lambda event: self._step(self._visible_rows())
        )
        self._canvas.bind("<Home>", lambda event: self._select_index(0))
        self._canvas.bind("<End>", lambda event: self._select_index(-1))

    @staticmethod
    def owns(widget):
        """True for a table or any of its inner widgets."""
        return isinstance(widget, GridTable) or getattr(
            widget, "_grid_table", None
        ) is not None

    # ------------------------------------------------------- treeview API
    def heading(self, key, text=None, anchor=None):
        cfg = self._headings[key]
        if text is not None:
            cfg["text"] = str(text)
        if anchor is not None:
            cfg["anchor"] = anchor
        self._schedule_redraw()

    def column(self, key, width=None, minwidth=None, anchor=None, stretch=None):
        cfg = self._columns_cfg[key]
        if width is not None:
            cfg["width"] = max(1, int(width))
        if minwidth is not None:
            cfg["minwidth"] = int(minwidth)
        if anchor is not None:
            cfg["anchor"] = anchor
        if stretch is not None:
            cfg["stretch"] = bool(stretch)
        self._schedule_redraw()

    # ------------------------------------------------------------- filtering
    def set_filter(self, key, text):
        """Show only rows whose value in ``key`` contains ``text``."""
        if key not in self._columns:
            return
        text = str(text).strip()
        if text:
            self._filters[key] = text
        else:
            self._filters.pop(key, None)
        self._visible_dirty = True
        self._ensure_visible()
        self._top = 0
        self._schedule_redraw()

    _FILTER_OPERATOR = re.compile(r"^(>=|<=|==|=|>|<)\s*(.+)$")

    def _filter_accepts(self, value, text, numeric):
        """Contains match, or a numeric comparison when an operator is used."""
        if numeric:
            match = self._FILTER_OPERATOR.match(text)
            if match:
                try:
                    target = float(match.group(2).strip().replace(",", "."))
                except ValueError:
                    target = None
                if target is not None:
                    try:
                        number = float(value)
                    except (TypeError, ValueError):
                        return False
                    operator = match.group(1)
                    if operator == ">":
                        return number > target
                    if operator == "<":
                        return number < target
                    if operator == ">=":
                        return number >= target
                    if operator == "<=":
                        return number <= target
                    # "=" and "==": tolerate display rounding
                    return abs(number - target) <= 1e-9 * max(1.0, abs(target))
        return text.casefold() in value.casefold()

    def _sort_value(self, key, value):
        if key in self._numeric_columns:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
        return value.casefold() if value else None

    def _ensure_visible(self):
        if not self._visible_dirty:
            return
        filters = {
            key: text
            for key, text in self._filters.items()
            if text
        }
        if not filters:
            visible = list(range(len(self._rows)))
        else:
            positions = {
                key: self._columns.index(key)
                for key in filters if key in self._columns
            }
            visible = []
            for position, cells in enumerate(self._rows):
                matched = True
                for key, text in filters.items():
                    column = positions.get(key)
                    if column is None:
                        continue
                    value = cells[column] if column < len(cells) else ""
                    if not self._filter_accepts(
                        value, text.casefold(), key in self._numeric_columns
                    ):
                        matched = False
                        break
                if matched:
                    visible.append(position)

        if self._sort_key in self._columns:
            column = self._columns.index(self._sort_key)
            valued, blanks = [], []
            for position in visible:
                cells = self._rows[position]
                value = self._sort_value(
                    self._sort_key,
                    cells[column] if column < len(cells) else "",
                )
                if value is None:
                    blanks.append(position)
                else:
                    valued.append((value, position))
            valued.sort(key=lambda item: item[0], reverse=self._sort_reverse)
            visible = [position for _value, position in valued] + blanks
        self._visible = visible
        self._visible_dirty = False

    def _toggle_sort(self, key):
        """Header click: ascending, descending, then unsorted."""
        if key not in self._columns:
            return
        if self._sort_key == key:
            if not self._sort_reverse:
                self._sort_reverse = True
            else:
                self._sort_key = None
                self._sort_reverse = False
        else:
            self._sort_key = key
            self._sort_reverse = False
        self._visible_dirty = True
        self._ensure_visible()
        self._top = 0
        self._schedule_redraw()

    def _prompt_filter(self, key, event=None):
        """Clicking a column heading asks for the text to keep."""
        if key not in self._headings:
            return
        heading = self._headings[key]["text"]
        if key in self._numeric_columns:
            prompt = (
                f"Show rows where “{heading}” matches:\n"
                "> 3   < 3   >= 3   <= 3   = 3\n"
                "or plain text to search inside the value.\n"
                "(leave blank to show every row)"
            )
        else:
            prompt = (
                f"Show rows where “{heading}” contains:\n"
                "(leave blank to show every row)"
            )
        value = simpledialog.askstring(
            "Filter column", prompt,
            initialvalue=self._filters.get(key, ""),
            parent=self._canvas,
        )
        if value is not None:
            self.set_filter(key, value)

    def insert(self, parent, index, iid=None, **kwargs):
        if iid is None:
            iid = f"I{self._next_id:03d}"
            self._next_id += 1
        values = kwargs.get("values", ())
        if isinstance(values, str):
            values = (values,)
        cells = tuple("" if value is None else str(value) for value in values)
        if index == "end" or index is None:
            # the app always appends; keeping that O(1) matters when a table
            # is rebuilt with thousands of rows
            self._positions[iid] = len(self._rows)
            self._rows.append(cells)
            self._ids.append(iid)
        else:
            position = max(0, min(int(index), len(self._rows)))
            self._rows.insert(position, cells)
            self._ids.insert(position, iid)
            self._reindex()
        self._visible_dirty = True
        self._schedule_redraw()
        return iid

    def delete(self, *items):
        if not items:
            return
        doomed = {iid for iid in items if iid in self._positions}
        if not doomed:
            return
        keep = [
            (iid, row)
            for iid, row in zip(self._ids, self._rows)
            if iid not in doomed
        ]
        self._ids = [iid for iid, _ in keep]
        self._rows = [row for _, row in keep]
        self._selection = [iid for iid in self._selection if iid not in doomed]
        if self._focus in doomed:
            self._focus = None
        self._reindex()
        self._visible_dirty = True
        self._schedule_redraw()

    def get_children(self, item=""):
        return tuple(self._ids)

    def _reindex(self):
        self._positions = {
            iid: position for position, iid in enumerate(self._ids)
        }

    def item(self, iid, option=None, **kwargs):
        position = self._positions[iid]
        if "values" in kwargs:
            values = kwargs["values"]
            if isinstance(values, str):
                values = (values,)
            self._rows[position] = tuple(
                "" if value is None else str(value) for value in values
            )
            self._visible_dirty = True
            self._schedule_redraw()
        if option == "values":
            return tuple(self._rows[position])
        if option == "text":
            cells = self._rows[position]
            return cells[0] if cells else ""
        if option is not None:
            return ""
        return {"values": tuple(self._rows[position])}

    def selection(self):
        return tuple(self._selection)

    def selection_set(self, items):
        if isinstance(items, str):
            items = [items]
        chosen = [iid for iid in items if iid in self._positions]
        if self._selectmode == "browse":
            chosen = chosen[-1:]
        self._selection = chosen
        if chosen:
            self._focus = chosen[-1]
            self._anchor = chosen[-1]
        else:
            self._anchor = None
        self._schedule_redraw()

    def focus(self, iid=None):
        if iid is None:
            return self._focus or ""
        self._focus = iid if iid in self._positions else None
        return self._focus or ""

    def see(self, iid):
        position = self._positions.get(iid)
        if position is None:
            return
        self._ensure_visible()
        try:
            position = self._visible.index(position)
        except ValueError:
            return  # filtered out
        visible = self._visible_rows()
        if position < self._top:
            self._top = position
        elif position >= self._top + visible:
            self._top = position - visible + 1
        self._schedule_redraw()

    def index(self, iid):
        return self._positions.get(iid, -1)

    def exists(self, iid):
        return iid in self._positions

    def configure(self, cnf=None, **kwargs):
        for key in ("yscrollcommand", "xscrollcommand"):
            if key in kwargs:
                setattr(self, "_yscroll" if key[0] == "y" else "_xscroll",
                        kwargs.pop(key))
        if "selectmode" in kwargs:
            self._selectmode = str(kwargs.pop("selectmode"))
        if kwargs:
            return tk.Frame.configure(self, cnf, **kwargs)
        return tk.Frame.configure(self, cnf)

    config = configure

    def bind(self, sequence=None, func=None, add=None):
        """``<Double-Button-1>`` becomes a pair of clicks the table detects."""
        if sequence == "<Double-Button-1>":
            if func is not None:
                if add:
                    self._double_callbacks.append(func)
                else:
                    self._double_callbacks = [func]
            return None
        return tk.Frame.bind(self, sequence, func, add)

    # ------------------------------------------------------------ scrollbars
    def yview(self, *args):
        self._ensure_visible()
        total = len(self._visible)
        visible = self._visible_rows()
        max_top = max(0, total - visible)
        if args:
            if args[0] == "moveto" and len(args) > 1:
                self._top = int(round(float(args[1]) * total))
            elif args[0] == "scroll" and len(args) > 2:
                amount = int(args[1])
                if args[2] == "pages":
                    amount *= max(1, visible)
                self._top += amount
            self._top = max(0, min(self._top, max_top))
            self._schedule_redraw()
            return None
        if total <= visible or total == 0:
            return (0.0, 1.0)
        return (
            self._top / total,
            min(1.0, (self._top + visible) / total),
        )

    def xview(self, *args):
        width = self._canvas.winfo_width() - 2
        total = sum(cfg["width"] for cfg in self._columns_cfg.values())
        max_off = max(0, total - width)
        if args:
            if args[0] == "moveto" and len(args) > 1:
                self._xoff = int(round(float(args[1]) * total))
            elif args[0] == "scroll" and len(args) > 2:
                amount = int(args[1])
                if args[2] == "pages":
                    amount *= max(1, width)
                else:
                    amount *= WHEEL_X
                self._xoff += amount
            self._xoff = max(0, min(self._xoff, max_off))
            self._schedule_redraw()
            return None
        if max_off <= 0:
            return (0.0, 1.0)
        first = self._xoff / total
        last = (self._xoff + width) / total
        return (first, min(1.0, last))

    # ------------------------------------------------------------- drawing
    def _schedule_redraw(self):
        if self._redraw_job is not None:
            return
        try:
            self._redraw_job = self.after_idle(self._redraw)
        except tk.TclError:
            self._redraw_job = None

    def _visible_rows(self):
        height = self._canvas.winfo_height()
        if height <= 1:
            return self._height
        return max(1, (height - self._head_height - 2) // self._row_height)

    def _render_widths(self, available):
        """Column widths, with spare space shared by the stretch columns."""
        widths = [self._columns_cfg[key]["width"] for key in self._columns]
        spare = available - sum(widths)
        stretch = [
            index
            for index, key in enumerate(self._columns)
            if self._columns_cfg[key]["stretch"]
        ]
        if spare > 0 and stretch:
            share, remainder = divmod(spare, len(stretch))
            for index in stretch:
                widths[index] += share
            widths[stretch[-1]] += remainder
        return widths

    def _redraw(self):
        self._redraw_job = None
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return

        canvas = self._canvas
        canvas.delete("all")
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        if width <= 2 or height <= 2:
            return

        self._ensure_visible()
        widths = self._render_widths(width - 2)
        total_width = sum(widths)
        self._xoff = max(0, min(self._xoff, max(0, total_width - (width - 2))))

        # heading row; the right marker filters, a click on the rest sorts
        x = 1 - self._xoff
        head_bottom = 1 + self._head_height
        for key, column_width in zip(self._columns, widths):
            canvas.create_rectangle(
                x, 1, x + column_width, head_bottom,
                fill=self._head_bg, outline=GRID,
            )
            anchor = (
                self._headings[key]["anchor"]
                or self._columns_cfg[key]["anchor"]
            )
            active_filter = bool(self._filters.get(key))
            heading_ink = self._sel_bg if active_filter else self._head_fg
            self._draw_text(
                x, 1, column_width, self._head_height,
                self._headings[key]["text"], anchor, heading_ink,
                self._head_font,
            )
            if self._sortable and self._sort_key == key:
                canvas.create_text(
                    x + 3, 2,
                    text="▼" if self._sort_reverse else "▲",
                    anchor="nw", font=self._head_font,
                    fill=self._sel_bg,
                )
            if self._filterable:
                # filled marker and blue heading when this column filters;
                # the small corner position survives narrow/truncated headings
                canvas.create_text(
                    x + column_width - 3, 2,
                    text="▼" if active_filter else "▽",
                    anchor="ne", font=self._head_font,
                    fill=heading_ink if active_filter else GRID,
                )
            x += column_width

        # visible data rows only
        total = len(self._visible)
        visible = max(1, (height - head_bottom - 1) // self._row_height)
        self._top = max(0, min(self._top, max(0, total - visible)))
        selected = set(self._selection)
        y = head_bottom
        for position in range(self._top, min(total, self._top + visible)):
            actual = self._visible[position]
            values = self._rows[actual]
            chosen = self._ids[actual] in selected
            fill = self._sel_bg if chosen else self._bg
            ink = self._sel_fg if chosen else self._fg
            x = 1 - self._xoff
            for column, (key, column_width) in enumerate(zip(self._columns, widths)):
                canvas.create_rectangle(
                    x, y, x + column_width, y + self._row_height,
                    fill=fill, outline=GRID,
                )
                text = values[column] if column < len(values) else ""
                if text:
                    self._draw_text(
                        x, y, column_width, self._row_height, text,
                        self._columns_cfg[key]["anchor"], ink, self._font,
                    )
                x += column_width
            y += self._row_height

        self._notify_scrollbars(visible)

    def _draw_text(self, x, y, width, height, text, anchor, ink, font):
        pad = CELL_PAD
        if anchor == "e":
            tx, ta = x + width - pad, "e"
        elif anchor == "center":
            tx, ta = x + width / 2, "center"
        else:
            tx, ta = x + pad, "w"
        label = self._fit_text(font, text, width - 2 * pad)
        if label:
            self._canvas.create_text(
                tx, y + height / 2, text=label, anchor=ta,
                font=font, fill=ink,
            )

    @staticmethod
    def _fit_text(font, text, maximum):
        """Shorten a value so it stays inside its cell."""
        if maximum <= 0 or not text:
            return ""
        if font.measure(text) <= maximum:
            return text
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if font.measure(text[:middle] + "…") <= maximum:
                low = middle
            else:
                high = middle - 1
        return text[:low] + "…" if low else ""

    def _notify_scrollbars(self, visible):
        try:
            self._update_scrollbars(visible)
        except tk.TclError:
            # a scrollbar can already be gone while the table is being closed
            pass

    def _update_scrollbars(self, visible):
        if self._yscroll is not None:
            total = len(self._visible)
            if total <= visible or total == 0:
                self._yscroll(0.0, 1.0)
            else:
                self._yscroll(self._top / total,
                              min(1.0, (self._top + visible) / total))
        if self._xscroll is not None:
            first, last = self.xview()
            self._xscroll(first, last)

    # ----------------------------------------------------------- interaction
    def _on_configure(self, event=None):
        self._schedule_redraw()

    def _row_at(self, y):
        if y < 1 + self._head_height:
            return None
        self._ensure_visible()
        position = self._top + int((y - 1 - self._head_height) // self._row_height)
        if 0 <= position < len(self._visible):
            return self._visible[position]
        return None

    def _heading_hit(self, x):
        """Return (column, on_filter_marker) for a click in the heading row."""
        widths = self._render_widths(self._canvas.winfo_width() - 2)
        cursor = 1 - self._xoff
        for key, width in zip(self._columns, widths):
            right = cursor + width
            if cursor <= x < right:
                # the filter marker is drawn in the last ~16 px of the cell
                return key, (self._filterable and x >= right - 18)
            cursor = right
        return None, False

    def _select_index(self, position):
        """Select a *visible* position; hidden rows are skipped."""
        self._ensure_visible()
        if not self._visible:
            return
        if position < 0:
            position = len(self._visible) - 1
        position = max(0, min(position, len(self._visible) - 1))
        self._choose(self._ids[self._visible[position]])

    def _choose(self, iid):
        changed = self._selection != [iid]
        self._selection = [iid]
        self._focus = iid
        self._anchor = iid
        self.see(iid)
        self._schedule_redraw()
        if changed:
            self.event_generate("<<TreeviewSelect>>", when="tail")

    def _toggle_selection(self, iid):
        """Ctrl-click: add or remove one row without clearing the rest."""
        if iid in self._selection:
            self._selection = [item for item in self._selection if item != iid]
        else:
            self._selection.append(iid)
        self._focus = iid
        self._anchor = iid
        self.see(iid)
        self._schedule_redraw()
        self.event_generate("<<TreeviewSelect>>", when="tail")

    def _extend_selection(self, iid):
        """Shift-click: select the visible range from the anchor to ``iid``."""
        self._ensure_visible()
        anchor = self._anchor
        anchor_position = self._positions.get(anchor)
        if anchor_position is None or anchor_position not in self._visible:
            anchor_position = self._positions.get(iid)
        target_position = self._positions.get(iid)
        if anchor_position is None or target_position is None:
            self._choose(iid)
            return
        try:
            start = self._visible.index(anchor_position)
            end = self._visible.index(target_position)
        except ValueError:
            self._choose(iid)
            return
        if start > end:
            start, end = end, start
        self._selection = [
            self._ids[position] for position in self._visible[start:end + 1]
        ]
        self._focus = iid
        self._schedule_redraw()
        self.event_generate("<<TreeviewSelect>>", when="tail")

    def _step(self, delta):
        self._ensure_visible()
        if not self._visible:
            return "break"
        current = self._positions.get(self._selection[0]) if self._selection else None
        try:
            position = self._visible.index(current)
        except ValueError:
            position = -1 if delta < 0 else 0
        self._select_index(position + delta)
        return "break"

    def _on_click(self, event):
        self._canvas.focus_set()
        if event.y < 1 + self._head_height:
            key, on_marker = self._heading_hit(event.x)
            if key is not None:
                if on_marker:
                    self._prompt_filter(key)
                elif self._sortable:
                    self._toggle_sort(key)
            return "break"
        position = self._row_at(event.y)
        if position is None:
            self._last_click = None
            if self._selection:
                self._selection = []
                self._focus = None
                self._anchor = None
                self._schedule_redraw()
                self.event_generate("<<TreeviewSelect>>", when="tail")
            return "break"
        iid = self._ids[position]
        # Ctrl toggles one row, Shift extends from the anchor.  Both are only
        # meaningful for tables that opted into extended selection.
        modified = bool(event.state & (0x0001 | 0x0004))
        if self._selectmode == "extended" and modified:
            if event.state & 0x0004:
                self._toggle_selection(iid)
            else:
                self._extend_selection(iid)
        else:
            self._choose(iid)
        # second click on the same row, quickly: hand it to the double-click
        # handlers the window registered.  A modified click is a selection
        # gesture, not a double-click on the component.
        if self._double_callbacks and not modified:
            now = time.monotonic()
            last = self._last_click
            if last is not None and last[0] == iid and now - last[1] <= 0.5:
                self._last_click = None
                for callback in list(self._double_callbacks):
                    callback(event)
            else:
                self._last_click = (iid, now)
        return "break"

    def _on_wheel(self, event):
        if not event.delta:
            return "break"
        self._ensure_visible()
        rows = -WHEEL_ROWS if event.delta > 0 else WHEEL_ROWS
        total = len(self._visible)
        visible = self._visible_rows()
        self._top = max(0, min(self._top + rows, max(0, total - visible)))
        self._schedule_redraw()
        return "break"

    def _on_shift_wheel(self, event):
        if not event.delta:
            return "break"
        self.xview("scroll", -1 if event.delta > 0 else 1, "units")
        return "break"
