#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Compound names for converted chromatograms.

A Waters or Thermo MRM method names its transitions only by m/z, and the mzML
that msconvert writes keeps those numbers but not the compound names.  Such a
dataset usually ships with a small table that pairs each transition with its
compound:

    Compound, Retention Time (min), RT Window (min), Polarity,
    Precursor (m/z), Product (m/z), Collision Energy (V), ...

This module reads that table and answers "which compound has this precursor
and product m/z?".  AB SCIEX ids carry the name themselves (``name=His(1)``),
so the table is optional there; it is used only when a transition matches.

The table is matched with a small m/z tolerance, because the vendor writes
269 while the table may say 269.0.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from pathlib import Path

# how close the m/z in the chromatogram id has to be to the table value
DEFAULT_TOLERANCE = 0.05


# --------------------------------------------------------------- columns
# header aliases, normalised once: lower case, spaces collapsed, full-width
# brackets folded to ascii.  The files come from vendors and from users, so
# English and Chinese headings both appear.
_COLUMN_ALIASES = {
    "compound": {
        "compound", "compound name", "component", "name", "analyte",
        "化合物", "化合物名称", "名称", "组分",
    },
    "precursor": {
        "precursor", "precursor (m/z)", "precursor m/z", "q1", "q1 (m/z)",
        "q1 m/z", "母离子", "母离子 (m/z)", "前体离子", "前体离子 (m/z)",
    },
    "product": {
        "product", "product (m/z)", "product m/z", "q3", "q3 (m/z)",
        "q3 m/z", "子离子", "子离子 (m/z)", "产物离子", "产物离子 (m/z)",
    },
    "polarity": {
        "polarity", "ion mode", "mode", "极性", "离子模式",
    },
    "retention": {
        "retention time", "retention time (min)", "rt", "rt (min)",
        "保留时间", "保留时间 (min)",
    },
    "window": {
        "rt window", "rt window (min)", "retention time window",
        "retention time window (min)", "window", "窗口", "保留时间窗口",
        "保留时间窗口 (min)",
    },
}


def _normalise(text) -> str:
    text = str(text or "").strip().lower()
    text = text.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", " ", text)


def _header_index(header) -> dict[str, int]:
    """Column name -> position, for every heading the table can use."""
    index = {}
    for position, cell in enumerate(header):
        key = _normalise(cell)
        for column, aliases in _COLUMN_ALIASES.items():
            if key in aliases and column not in index:
                index[column] = position
                break
    return index


def _number(text) -> float | None:
    text = str(text or "").strip().replace(" ", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        # a decimal comma ("367,15") is accepted, a thousands group is not
        if text.count(",") == 1:
            try:
                return float(text.replace(",", "."))
            except ValueError:
                pass
    return None


def _polarity(text) -> str:
    text = _normalise(text)
    if not text:
        return ""
    if text.startswith(("neg", "-", "阴", "esi-")):
        return "negative"
    if text.startswith(("pos", "+", "阳", "esi+")):
        return "positive"
    return text


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gbk", "utf-16"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", "replace")


# ------------------------------------------------------------------ model
@dataclass(frozen=True)
class CompoundEntry:
    """One row of the table: a transition and the compound it belongs to."""

    name: str
    precursor: float | None = None
    product: float | None = None
    polarity: str = ""
    retention: float | None = None
    window: float | None = None

    def distance(self, precursor, product) -> float | None:
        """Combined m/z difference, or None when the row cannot match."""
        if self.precursor is None or self.product is None:
            return None
        return abs(self.precursor - precursor) + abs(self.product - product)


@dataclass
class CompoundTable:
    """The rows of a compound-name CSV."""

    path: Path
    entries: list[CompoundEntry]

    def __len__(self) -> int:
        return len(self.entries)

    def name_for(
        self,
        precursor,
        product,
        polarity=None,
        tolerance: float = DEFAULT_TOLERANCE,
    ) -> str | None:
        """
        The compound of one transition, or None when the table has no row
        whose precursor and product are both within ``tolerance`` m/z.

        The polarity is used only as a tie-breaker: Waters ids often do not
        record it, and a Q1/Q3 pair is nearly always unique without it.
        """
        if precursor is None or product is None:
            return None
        wanted = _polarity(polarity)
        match = None
        best = None
        for entry in self.entries:
            distance = entry.distance(precursor, product)
            if distance is None:
                continue
            if (
                abs(entry.precursor - precursor) > tolerance
                or abs(entry.product - product) > tolerance
            ):
                continue
            if (
                wanted and entry.polarity
                and entry.polarity != wanted
            ):
                continue
            if best is None or distance < best:
                best = distance
                match = entry
        return match.name if match is not None else None


# ------------------------------------------------------------------- io
def load(path) -> CompoundTable:
    """Read a compound-name CSV; raises ValueError when it is not one."""
    path = Path(path)
    try:
        text = _decode(path.read_bytes())
    except OSError as err:
        raise ValueError(f"Cannot read {path.name}: {err}") from err

    rows = list(csv.reader(io.StringIO(text)))
    rows = [row for row in rows if any(str(cell).strip() for cell in row)]
    if not rows:
        raise ValueError(f"{path.name} is empty.")

    index = _header_index(rows[0])
    missing = [name for name in ("compound", "precursor", "product") if name not in index]
    if missing:
        raise ValueError(
            f"{path.name} has no {', '.join(missing)} column. "
            "The table needs Compound, Precursor (m/z) and Product (m/z)."
        )

    def cell(row, column):
        position = index.get(column)
        if position is None or position >= len(row):
            return ""
        return row[position]

    entries = []
    for row in rows[1:]:
        # display names use ASCII brackets, even when the CSV has full-width
        # Chinese parentheses
        name = (
            str(cell(row, "compound"))
            .replace("（", "(").replace("）", ")")
            .strip()
        )
        if not name:
            continue
        entry = CompoundEntry(
            name=name,
            precursor=_number(cell(row, "precursor")),
            product=_number(cell(row, "product")),
            polarity=_polarity(cell(row, "polarity")),
            retention=_number(cell(row, "retention")),
            window=_number(cell(row, "window")),
        )
        if entry.precursor is None and entry.product is None:
            continue
        entries.append(entry)

    if not entries:
        raise ValueError(
            f"{path.name} contains no row with a compound and an m/z value."
        )
    return CompoundTable(path, entries)


