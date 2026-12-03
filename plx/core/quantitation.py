#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Quantitation methods for Peak Layer eXtractor.

A method is the MultiQuant-style definition of an analysis, separate from the
samples it is applied to:

    channels  -> analytes, each with an optional internal standard, its own
                 retention-time window and, when tuned on a representative
                 sample, its own integration settings
    standards -> named concentration levels
    curve     -> how ratio is turned into concentration

The module has no tkinter import, so the panel and any command-line driver can
share it.  It reuses :mod:`batch` for the actual peak fitting: each
analyte channel is fitted exactly like a batch run inside its own window.
"""

from __future__ import annotations

import json
import math
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable

import numpy as np
from scipy import optimize

from plx.core import batch
from plx.core import peak_analysis

METHOD_KIND = "peak-layer-extractor-method"
# version 2 adds per-analyte integration settings taken from a representative
# sample; version 3 adds per-analyte calibration model/weighting.  Older files
# still load and use the method-wide defaults.
METHOD_VERSION = 3

ROLE_UNKNOWN = "unknown"
ROLE_STANDARD = "standard"
ROLE_QC = "qc"
ROLES = (ROLE_UNKNOWN, ROLE_STANDARD, ROLE_QC)

CURVE_MODES = (
    "linear", "through_zero", "mean_response",
    "quadratic", "power", "wagner", "hill",
)
CURVE_LABELS = {
    "linear": "Linear",
    "through_zero": "Linear Through Zero",
    "mean_response": "Mean Response Factor",
    "quadratic": "Quadratic",
    "power": "Power",
    "wagner": "Wagner",
    "hill": "Hill",
}
# "None" stays available for methods saved before the extended list
WEIGHTS = ("none", "1/x", "1/x^2", "ln(x)", "1/y", "1/y^2", "ln(y)")
WEIGHT_LABELS = {
    "none": "None",
    "1/x": "1/x",
    "1/x^2": "1/x²",
    "ln(x)": "ln(x)",
    "1/y": "1/y",
    "1/y^2": "1/y²",
    "ln(y)": "ln(y)",
}


# --------------------------------------------------------------------- model
@dataclass(frozen=True)
class ChannelRef:
    """A chromatogram inside one mzML sample."""

    label: str
    index: int


@dataclass
class Analyte:
    """One compound, its channel and how it is quantified."""

    name: str
    channel: ChannelRef
    internal_standard: ChannelRef | None = None
    start: float | None = None
    end: float | None = None
    is_start: float | None = None
    is_end: float | None = None
    # Integration parameters tuned on the representative (method) sample.
    # None means the method-wide defaults in QuantMethod.settings apply.
    settings: batch.BatchSettings | None = None
    # Fit model and weighting for this component.  None means the method-wide
    # QuantMethod.calibration applies; the Calibration Curve view can set it
    # per component without touching the others.
    calibration: "Calibration | None" = None

    @property
    def window(self) -> str:
        return _window_label(self.start, self.end)


def analyte_window(analyte: Analyte, method: "QuantMethod"):
    """The retention-time window used for an analyte (method defaults last)."""
    start = analyte.start if analyte.start is not None else method.settings.start
    end = analyte.end if analyte.end is not None else method.settings.end
    return start, end


def internal_standard_window(analyte: Analyte, method: "QuantMethod"):
    """The retention-time window used for an analyte's internal standard."""
    start = analyte.is_start if analyte.is_start is not None else method.settings.start
    end = analyte.is_end if analyte.is_end is not None else method.settings.end
    return start, end


def analyte_settings(
    analyte: Analyte,
    method: "QuantMethod",
    default: batch.BatchSettings | None = None,
) -> batch.BatchSettings:
    """
    The settings used to integrate one analyte.

    An analyte tuned on the representative sample carries its own snapshot of
    window, smoothing, thresholds and fit limits, and that snapshot is applied
    to every sample.  Analytes without one use ``default`` (values currently
    on screen in the method pane) or the method-wide settings.
    """
    base = analyte.settings
    if base is None:
        base = method.settings if default is None else default
    start, end = analyte_window(analyte, method)
    return replace(base, start=start, end=end)


def _window_label(start, end) -> str:
    if start is None and end is None:
        return "whole trace"
    left = "start" if start is None else f"{start:g}"
    right = "end" if end is None else f"{end:g}"
    return f"{left}–{right} min"


@dataclass
class Level:
    """A standard concentration, shared by every analyte in the method."""

    name: str
    concentration: float


@dataclass
class Calibration:
    mode: str = "linear"
    weight: str = "1/x"


def analyte_calibration(analyte: Analyte, method: "QuantMethod") -> Calibration:
    """The fit/weighting used for one component (method default last)."""
    return analyte.calibration or method.calibration


@dataclass
class MethodSample:
    path: Path
    role: str = ROLE_UNKNOWN
    level: str = ""

    @property
    def name(self) -> str:
        return self.path.stem


@dataclass
class QuantMethod:
    name: str = "Method"
    unit: str = "ng/mL"
    analytes: list[Analyte] = field(default_factory=list)
    levels: list[Level] = field(default_factory=list)
    calibration: Calibration = field(default_factory=Calibration)
    settings: batch.BatchSettings = field(
        default_factory=batch.BatchSettings
    )
    samples: list[MethodSample] = field(default_factory=list)

    def level_named(self, name: str) -> Level | None:
        for level in self.levels:
            if level.name == name:
                return level
        return None

    def analyte_named(self, name: str) -> Analyte | None:
        for analyte in self.analytes:
            if analyte.name == name:
                return analyte
        return None

    # ------------------------------------------------------------ save/load
    def to_dict(self) -> dict:
        return {
            "kind": METHOD_KIND,
            "version": METHOD_VERSION,
            "name": self.name,
            "unit": self.unit,
            "calibration": {
                "mode": self.calibration.mode,
                "weight": self.calibration.weight,
            },
            "settings": _settings_dict(self.settings),
            "levels": [
                {"name": level.name, "concentration": level.concentration}
                for level in self.levels
            ],
            "analytes": [
                {
                    "name": analyte.name,
                    "channel": _channel_dict(analyte.channel),
                    "internal_standard": _channel_dict(analyte.internal_standard),
                    "start": analyte.start,
                    "end": analyte.end,
                    "is_start": analyte.is_start,
                    "is_end": analyte.is_end,
                    "settings": _settings_dict(analyte.settings),
                    "calibration": _calibration_dict(analyte.calibration),
                }
                for analyte in self.analytes
            ],
            "samples": [
                {
                    "path": str(sample.path),
                    "role": sample.role,
                    "level": sample.level,
                }
                for sample in self.samples
            ],
        }

    def save(self, path) -> None:
        path = Path(path)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2)

    @classmethod
    def from_dict(cls, data: dict) -> "QuantMethod":
        if not isinstance(data, dict) or data.get("kind") not in (None, METHOD_KIND):
            raise ValueError("This file is not a Peak Layer eXtractor method.")

        settings = _settings_from_dict(data.get("settings") or {})

        calibration_data = data.get("calibration") or {}
        curve = Calibration(
            mode=calibration_data.get("mode", "linear"),
            weight=calibration_data.get("weight", "1/x"),
        )
        if curve.mode not in CURVE_MODES:
            curve.mode = "linear"
        if curve.weight not in WEIGHTS:
            curve.weight = "1/x"

        analytes = []
        names = set()
        for entry in data.get("analytes") or []:
            channel = _channel_from_dict(entry.get("channel"))
            if channel is None:
                continue
            name = str(entry.get("name") or channel.label)
            if name in names:
                suffix = 2
                while f"{name} ({suffix})" in names:
                    suffix += 1
                name = f"{name} ({suffix})"
            names.add(name)
            own_settings = entry.get("settings")
            analytes.append(Analyte(
                name=name,
                channel=channel,
                internal_standard=_channel_from_dict(entry.get("internal_standard")),
                start=_optional_float(entry.get("start")),
                end=_optional_float(entry.get("end")),
                is_start=_optional_float(entry.get("is_start")),
                is_end=_optional_float(entry.get("is_end")),
                settings=(
                    _settings_from_dict(own_settings)
                    if isinstance(own_settings, dict) else None
                ),
                calibration=_calibration_from_dict(entry.get("calibration")),
            ))

        levels = []
        for entry in data.get("levels") or []:
            try:
                concentration = float(entry.get("concentration"))
            except (TypeError, ValueError):
                continue
            if math.isfinite(concentration):
                levels.append(Level(
                    name=str(entry.get("name") or f"L{len(levels) + 1}"),
                    concentration=concentration,
                ))

        samples = []
        for entry in data.get("samples") or []:
            raw_path = entry.get("path")
            if not raw_path:
                continue
            role = entry.get("role", ROLE_UNKNOWN)
            samples.append(MethodSample(
                path=Path(raw_path),
                role=role if role in ROLES else ROLE_UNKNOWN,
                level=str(entry.get("level") or ""),
            ))

        return cls(
            name=str(data.get("name") or "Method"),
            unit=str(data.get("unit") or "ng/mL"),
            analytes=analytes,
            levels=levels,
            calibration=curve,
            settings=settings,
            samples=samples,
        )

    @classmethod
    def load(cls, path) -> "QuantMethod":
        with open(path, "r", encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))


def _settings_dict(settings: batch.BatchSettings | None) -> dict | None:
    if settings is None:
        return None
    return {
        key: getattr(settings, key)
        for key in batch.BatchSettings.__dataclass_fields__
    }


def _channel_dict(channel: ChannelRef | None) -> dict | None:
    if channel is None:
        return None
    return {"label": channel.label, "index": int(channel.index)}


def _calibration_dict(calibration: Calibration | None) -> dict | None:
    if calibration is None:
        return None
    return {"mode": calibration.mode, "weight": calibration.weight}


def _calibration_from_dict(data) -> Calibration | None:
    if not isinstance(data, dict):
        return None
    mode = data.get("mode", "linear")
    weight = data.get("weight", "1/x")
    if mode not in CURVE_MODES or weight not in WEIGHTS:
        return None
    return Calibration(mode=str(mode), weight=str(weight))


def _channel_from_dict(data) -> ChannelRef | None:
    if not isinstance(data, dict):
        return None
    label = data.get("label")
    index = data.get("index")
    if not label:
        return None
    try:
        index = int(index)
    except (TypeError, ValueError):
        return None
    return ChannelRef(str(label), index)


def _optional_float(value):
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _settings_from_dict(data: dict) -> batch.BatchSettings:
    """Build settings from a method file, ignoring mistyped or missing values."""
    fields = set(batch.BatchSettings.__dataclass_fields__)
    values = {key: value for key, value in data.items() if key in fields}

    smoothing = values.get("smoothing")
    if smoothing is None or smoothing == "":
        smoothing = None
    else:
        try:
            smoothing = int(float(smoothing))
        except (TypeError, ValueError):
            smoothing = None
        if smoothing is not None and smoothing < 1:
            smoothing = None

    def positive(key, default):
        value = _optional_float(values.get(key))
        return default if value is None or value <= 0 else value

    overrides = {}
    for key in (
        "variation", "sigma_min", "sigma_max", "sigma_center",
        "gamma_min", "gamma_max", "gamma_center",
    ):
        overrides[key] = _optional_float(values.get(key))

    fronted = values.get("fronted", False)
    if isinstance(fronted, str):
        fronted = fronted.strip().lower() not in ("", "0", "false", "no")

    single_peak = values.get("single_peak", False)
    if isinstance(single_peak, str):
        single_peak = single_peak.strip().lower() not in ("", "0", "false", "no")

    return batch.BatchSettings(
        start=_optional_float(values.get("start")),
        end=_optional_float(values.get("end")),
        smoothing=smoothing,
        lamba=positive("lamba", 1e10),
        prominence_percent=positive("prominence_percent", 1.0),
        height_percent=positive("height_percent", 30.0),
        fronted=bool(fronted),
        single_peak=bool(single_peak),
        **overrides,
    )


# ---------------------------------------------------------------- measuring
@dataclass
class Measurement:
    """The quantified peak of one channel in one sample."""

    rt: float | None = None
    area: float | None = None
    sn: float | None = None
    status: str = "ok"
    message: str = ""


def measure_channel(
    traces,
    path: Path,
    channel: ChannelRef,
    start: float | None,
    end: float | None,
    settings: batch.BatchSettings,
    cancel=None,
) -> Measurement:
    """
    Fit one channel inside its window and keep the largest fitted peak.

    A quantitation method integrates up to one peak per channel in its window,
    which is what a transition normally contains; the largest fitted peak is
    therefore the compound, not a sum of every baseline wiggle.
    """
    task = batch.BatchTask(
        path=Path(path),
        trace_index=channel.index,
        trace_label=channel.label,
        sample=Path(path).stem,
        compound=channel.label,
    )
    local = replace(settings, start=start, end=end)
    outcome = batch.process_task(task, local, traces=traces, cancel=cancel)
    if not outcome.peaks:
        return Measurement(
            status=outcome.status,
            message=outcome.message or "No peak was fitted in this window.",
        )
    best = max(outcome.peaks, key=lambda peak: peak.area)
    if not math.isfinite(best.area) or best.area <= 0:
        return Measurement(
            status="error", message="The fitted peak has no positive area."
        )
    return Measurement(rt=best.retention, area=best.area, sn=best.sn)


@dataclass
class AnalyteResult:
    """One row of the method results table."""

    sample: str
    path: Path
    role: str
    level: str
    analyte: str
    channel_label: str
    channel_index: int
    rt: float | None = None
    area: float | None = None
    sn: float | None = None
    is_label: str = ""
    is_rt: float | None = None
    is_area: float | None = None
    ratio: float | None = None
    concentration: float | None = None
    curve: str = ""
    status: str = "ok"
    message: str = ""
    # MultiQuant's Peak Review flags: "Set Peak to 'Not Found'" clears the
    # integration, and the Used column keeps a point out of the calibration
    # curve without hiding its calculated concentration.
    found: bool = True
    used: bool = True


def measure_analyte(
    sample: MethodSample,
    method: QuantMethod,
    analyte: Analyte,
    traces,
    is_cache: dict | None = None,
    cancel=None,
) -> AnalyteResult:
    """Measure one analyte (and its internal standard) in one sample."""
    # an analyte tuned on the representative sample brings its own window,
    # smoothing, thresholds and fit limits; otherwise the method defaults
    # apply.  Both blank means the whole trace.
    settings = analyte_settings(analyte, method)
    measurement = measure_channel(
        traces, sample.path, analyte.channel,
        settings.start, settings.end, settings, cancel=cancel,
    )
    row = AnalyteResult(
        sample=sample.name,
        path=sample.path,
        role=sample.role,
        level=sample.level,
        analyte=analyte.name,
        channel_label=analyte.channel.label,
        channel_index=analyte.channel.index,
        rt=measurement.rt,
        area=measurement.area,
        sn=measurement.sn,
        status=measurement.status,
        message=measurement.message,
        found=measurement.area is not None,
    )

    if analyte.internal_standard is not None:
        row.is_label = analyte.internal_standard.label
        is_start, is_end = internal_standard_window(analyte, method)
        key = (
            str(sample.path), analyte.internal_standard.index,
            analyte.internal_standard.label, is_start, is_end,
        )
        is_measurement = None if is_cache is None else is_cache.get(key)
        if is_measurement is None:
            is_measurement = measure_channel(
                traces, sample.path, analyte.internal_standard,
                is_start, is_end, settings,
                cancel=cancel,
            )
            if is_cache is not None:
                is_cache[key] = is_measurement
        row.is_rt = is_measurement.rt
        row.is_area = is_measurement.area
        if measurement.area and is_measurement.area:
            row.ratio = measurement.area / is_measurement.area
        elif row.status == "ok":
            row.status = "no IS"
            row.message = is_measurement.message or "No internal-standard peak."
    elif measurement.area:
        row.ratio = measurement.area

    return row


def analyse_sample(
    sample: MethodSample,
    method: QuantMethod,
    traces,
    is_cache: dict | None = None,
    cancel=None,
) -> list[AnalyteResult]:
    """Quantify every analyte of the method in one sample."""
    rows = []
    for analyte in method.analytes:
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Method run cancelled.")
        rows.append(
            measure_analyte(
                sample, method, analyte, traces,
                is_cache=is_cache, cancel=cancel,
            )
        )
    return rows


def run_component(
    samples: Iterable[MethodSample],
    method: QuantMethod,
    analyte_name: str,
    *,
    on_result: Callable[[AnalyteResult], None] | None = None,
    on_progress: Callable[[int, int, MethodSample], None] | None = None,
    cancel=None,
) -> list[AnalyteResult]:
    """
    Re-integrate one component across every sample.

    This is MultiQuant's "Update Quantitation Method for Component": the
    component's tuned window and integration settings are applied to all
    samples without touching the other components.
    """
    analyte = method.analyte_named(analyte_name)
    if analyte is None:
        raise ValueError(f"Unknown component “{analyte_name}”.")
    samples = list(samples)
    total = max(1, len(samples))
    rows: list[AnalyteResult] = []
    is_cache: dict = {}
    for done, sample in enumerate(samples):
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Component update cancelled.")
        if on_progress is not None:
            on_progress(done, total, sample)
        try:
            traces = peak_analysis.read_mzml_traces(str(sample.path))
        except Exception as err:
            row = AnalyteResult(
                sample=sample.name, path=sample.path, role=sample.role,
                level=sample.level, analyte=analyte.name,
                channel_label=analyte.channel.label,
                channel_index=analyte.channel.index,
                status="error",
                message=f"Cannot read {sample.path.name}: {err}",
                found=False,
            )
        else:
            is_cache.clear()
            row = measure_analyte(
                sample, method, analyte, traces,
                is_cache=is_cache, cancel=cancel,
            )
        rows.append(row)
        if on_result is not None:
            on_result(row)
    if on_progress is not None:
        on_progress(total, total, samples[-1] if samples else None)
    return rows


# -------------------------------------------------------------- calibration
def _signed(value, digits=3) -> str:
    """' + 1.2' / ' − 1.2' for the equation line."""
    sign = "+" if value >= 0 else "−"
    return f" {sign} {abs(value):.{digits}g}"


def _model_values(mode: str, params: dict, x):
    """Evaluate one calibration model at the concentrations ``x``."""
    x = np.asarray(x, dtype=float)
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        if mode == "linear":
            return params["a"] * x + params["b"]
        if mode in ("through_zero", "mean_response"):
            return params["a"] * x
        if mode == "quadratic":
            return params["a"] * x * x + params["b"] * x + params["c"]
        if mode == "wagner":
            return params["a"] * x * x + params["b"] * x
        if mode == "power":
            return params["a"] * np.power(x, params["b"])
        n = params["n"]
        ratio = np.power(x / params["k"], n)
        return params["vmax"] * ratio / (1.0 + ratio)


def _positive_quadratic_root(a, b, c):
    """Smallest positive solution of a·x² + b·x + c = 0, or None."""
    if abs(a) < 1e-15:
        if b == 0:
            return None
        value = -c / b
        return value if value > 0 else None
    disc = b * b - 4 * a * c
    if disc < 0:
        return None
    root = math.sqrt(disc)
    candidates = [(-b - root) / (2 * a), (-b + root) / (2 * a)]
    positive = [r for r in candidates if math.isfinite(r) and r > 0]
    return min(positive) if positive else None


@dataclass
class CalibrationFit:
    analyte: str
    params: dict
    r2: float
    n: int
    mode: str
    weight: str
    unit: str

    # slope/intercept remain for the CSV export and for models that have
    # them; nonlinear fits leave them None
    @property
    def slope(self):
        if self.mode in ("linear", "through_zero", "mean_response"):
            return self.params.get("a")
        return None

    @property
    def intercept(self):
        if self.mode == "linear":
            return self.params.get("b")
        if self.mode in ("through_zero", "mean_response"):
            return 0.0
        return None

    @property
    def equation(self) -> str:
        p = self.params
        if self.mode == "linear":
            return (
                f"ratio = {p['a']:.6g} · conc"
                f"{_signed(p['b'], 3)}"
            )
        if self.mode in ("through_zero", "mean_response"):
            return f"ratio = {p['a']:.6g} · conc"
        if self.mode == "quadratic":
            return (
                f"ratio = {p['a']:.4g} · conc²"
                f"{_signed(p['b'], 4)} · conc"
                f"{_signed(p['c'], 4)}"
            )
        if self.mode == "power":
            return f"ratio = {p['a']:.4g} · conc^{p['b']:.4g}"
        if self.mode == "wagner":
            return (
                f"ratio = {p['a']:.4g} · conc²"
                f"{_signed(p['b'], 4)} · conc"
            )
        n = p["n"]
        return (
            f"ratio = {p['vmax']:.4g} · conc^{n:.3g} / "
            f"({p['k']:.4g}^{n:.3g} + conc^{n:.3g})"
        )

    def predict(self, concentrations):
        return _model_values(self.mode, self.params, concentrations)

    def concentration(self, ratio: float) -> float | None:
        if ratio is None or not math.isfinite(ratio):
            return None
        y = float(ratio)
        p = self.params
        try:
            if self.mode == "linear":
                a = p["a"]
                value = None if a == 0 else (y - p["b"]) / a
            elif self.mode in ("through_zero", "mean_response"):
                a = p["a"]
                value = None if a == 0 else y / a
            elif self.mode in ("quadratic", "wagner"):
                value = _positive_quadratic_root(
                    p["a"], p["b"], p.get("c", 0.0) - y
                )
            elif self.mode == "power":
                a, b = p["a"], p["b"]
                value = (
                    None if a == 0 or b == 0 or y / a <= 0
                    else (y / a) ** (1.0 / b)
                )
            else:  # hill
                vmax, k, n = p["vmax"], p["k"], p["n"]
                if not (0 < y < vmax) or k <= 0 or n == 0:
                    value = None
                else:
                    value = k * (y / (vmax - y)) ** (1.0 / n)
        except (ArithmeticError, ValueError):
            return None
        return value if value is not None and math.isfinite(value) else None


def _weight_factors(x: np.ndarray, y: np.ndarray, weight: str):
    """Per-point weights and a mask where the weight is usable (> 0)."""
    if weight == "none":
        return np.ones_like(x), np.ones(x.shape, dtype=bool)
    with np.errstate(divide="ignore", invalid="ignore"):
        if weight == "1/x":
            w = 1.0 / np.abs(x)
        elif weight == "1/x^2":
            w = 1.0 / np.square(np.abs(x))
        elif weight == "ln(x)":
            w = np.log(x)
        elif weight == "1/y":
            w = 1.0 / np.abs(y)
        elif weight == "1/y^2":
            w = 1.0 / np.square(np.abs(y))
        elif weight == "ln(y)":
            w = np.log(y)
        else:
            w = np.ones_like(x)
    return w, np.isfinite(w) & (w > 0)


def _r2(y: np.ndarray, predicted: np.ndarray, w: np.ndarray) -> float:
    """
    Weighted coefficient of determination.

    The residual weight is applied exactly as in the fit (squared), so a
    weighted fit is compared against the weighted mean of the observations.
    This keeps r² consistent with what the optimiser actually minimised; an
    unweighted r² on a 1/x² fit could even come out negative.
    """
    w2 = np.square(w)
    total = float(np.sum(w2))
    if total <= 0:
        return 1.0
    weighted_mean = float(np.sum(w2 * y) / total)
    ss_res = float(np.sum(w2 * np.square(y - predicted)))
    ss_tot = float(np.sum(w2 * np.square(y - weighted_mean)))
    return 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0


def _weighted_lstsq(design: np.ndarray, y: np.ndarray, w: np.ndarray):
    weighted = design * w[:, None]
    try:
        params, *_ = np.linalg.lstsq(weighted, w * y, rcond=None)
    except np.linalg.LinAlgError:
        return None
    return [float(value) for value in params]


def _fit_model(mode: str, x, y, w):
    """Parameters of one model, or None when the fit cannot be computed."""
    if mode == "linear":
        try:
            a, b = np.polyfit(x, y, 1, w=w)
        except (np.linalg.LinAlgError, ValueError):
            return None
        return {"a": float(a), "b": float(b)}

    if mode == "quadratic":
        try:
            a, b, c = np.polyfit(x, y, 2, w=w)
        except (np.linalg.LinAlgError, ValueError):
            return None
        return {"a": float(a), "b": float(b), "c": float(c)}

    if mode == "through_zero":
        fitted = _weighted_lstsq(x[:, None], y, w)
        return None if fitted is None else {"a": fitted[0]}

    if mode == "mean_response":
        keep = x != 0
        if not np.any(keep):
            return None
        rf = float(
            np.sum(w[keep] * (y[keep] / x[keep])) / np.sum(w[keep])
        )
        return {"a": rf}

    if mode == "wagner":
        design = np.column_stack([x * x, x])
        fitted = _weighted_lstsq(design, y, w)
        return None if fitted is None else {"a": fitted[0], "b": fitted[1]}

    if mode == "power":
        try:
            slope, intercept = np.polyfit(np.log(x), np.log(y), 1)
            start = (max(math.exp(intercept), 1e-12), slope)
            popt, _ = optimize.curve_fit(
                lambda xx, a, b: a * np.power(xx, b),
                x, y, p0=start, sigma=1.0 / w,
                bounds=([0.0, 0.05], [np.inf, 20.0]), maxfev=20000,
            )
        except (RuntimeError, ValueError, ArithmeticError, np.linalg.LinAlgError):
            return None
        return {"a": float(popt[0]), "b": float(popt[1])}

    # hill
    try:
        start = (max(float(np.max(y)) * 1.2, 1e-12), float(np.median(x)), 1.0)
        popt, _ = optimize.curve_fit(
            lambda xx, vmax, k, n: (
                vmax * np.power(xx / k, n)
                / (1.0 + np.power(xx / k, n))
            ),
            x, y, p0=start, sigma=1.0 / w,
            bounds=([0.0, np.finfo(float).tiny, 0.05], [np.inf, np.inf, 10.0]),
            maxfev=40000,
        )
    except (RuntimeError, ValueError, ArithmeticError, np.linalg.LinAlgError):
        return None
    return {"vmax": float(popt[0]), "k": float(popt[1]), "n": float(popt[2])}


def fit_curve(
    concentrations: Iterable[float],
    ratios: Iterable[float],
    mode: str,
    weight: str,
) -> tuple[dict, float, int] | None:
    """
    Least-squares fit of ratio against concentration.

    Returns ``(parameters, r2, n)`` or None when there are too few usable
    points.  Weighting follows the MultiQuant convention: the residual of each
    standard is multiplied by the weight, so 1/x gives low levels more say.
    """
    if mode not in CURVE_MODES:
        mode = "linear"
    if weight not in WEIGHTS:
        weight = "none"

    x = np.asarray(list(concentrations), dtype=float)
    y = np.asarray(list(ratios), dtype=float)
    keep = np.isfinite(x) & np.isfinite(y)
    if mode in ("power", "hill"):
        keep &= (x > 0) & (y > 0)
    if mode in ("through_zero", "mean_response"):
        keep &= x != 0
    x, y = x[keep], y[keep]
    w, usable = _weight_factors(x, y, weight)
    x, y, w = x[usable], y[usable], w[usable]

    distinct = np.unique(x).size
    minimum = {
        "linear": 2, "through_zero": 1, "mean_response": 1,
        "quadratic": 3, "power": 2, "wagner": 2, "hill": 3,
    }[mode]
    if x.size < max(2, minimum) or distinct < minimum:
        return None

    params = _fit_model(mode, x, y, w)
    if params is None:
        return None
    predicted = _model_values(mode, params, x)
    if not np.all(np.isfinite(predicted)):
        return None
    return params, _r2(y, predicted, w), int(x.size)


def fit_calibration(
    results: list[AnalyteResult], method: QuantMethod
) -> dict[str, CalibrationFit]:
    """Build one curve per analyte from the samples marked as standards."""
    fits: dict[str, CalibrationFit] = {}
    for analyte in method.analytes:
        concentrations, ratios = [], []
        for row in results:
            if row.analyte != analyte.name or row.role != ROLE_STANDARD:
                continue
            if not row.found or not row.used or row.ratio is None:
                continue
            level = method.level_named(row.level)
            if level is None:
                continue
            concentrations.append(level.concentration)
            ratios.append(row.ratio)
        if not concentrations:
            continue
        settings = analyte_calibration(analyte, method)
        curve = fit_curve(concentrations, ratios, settings.mode, settings.weight)
        if curve is None:
            continue
        params, r2, n = curve
        fits[analyte.name] = CalibrationFit(
            analyte=analyte.name,
            params=params,
            r2=r2,
            n=n,
            mode=settings.mode,
            weight=settings.weight,
            unit=method.unit,
        )
    return fits


def apply_calibration(
    results: list[AnalyteResult], method: QuantMethod
) -> dict[str, CalibrationFit]:
    """
    Fit the curves and fill every row's equation and concentration.

    Kept separate from the run so a row re-integrated by hand can be fed back
    and the whole table, including the other samples, recalculated.
    """
    fits = fit_calibration(results, method)
    for row in results:
        fit = fits.get(row.analyte)
        if fit is None:
            row.curve = ""
            row.concentration = None
            continue
        row.curve = fit.equation
        row.concentration = (
            fit.concentration(row.ratio) if row.found else None
        )
    return fits


# --------------------------------------------------------------- statistics
@dataclass
class StatisticRow:
    """One row of MultiQuant's Statistics table."""

    group: str
    role: str
    nominal: float | None
    n: int
    mean: float | None = None
    sd: float | None = None
    cv: float | None = None
    accuracy: float | None = None
    unit: str = ""


STAT_METRICS = {
    "concentration": "Calculated Concentration",
    "area": "Area",
    "ratio": "Area Ratio",
}

STAT_GROUPINGS = {
    "level": "Sample Type and Level",
    "role": "Sample Type",
}


def _row_metric(row: AnalyteResult, metric: str) -> float | None:
    if not row.found:
        return None
    if metric == "area":
        return row.area
    if metric == "ratio":
        return row.ratio
    return row.concentration


def _row_group(row: AnalyteResult, method: QuantMethod, grouping: str):
    role_label = {
        ROLE_STANDARD: "Standard",
        ROLE_QC: "QC",
    }.get(row.role, "Unknown")
    if grouping == "level":
        if row.role == ROLE_UNKNOWN or not row.level:
            return role_label, None
        level = method.level_named(row.level)
        nominal = level.concentration if level is not None else None
        return f"{role_label} {row.level}", nominal
    return role_label, None


def statistics(
    results: list[AnalyteResult],
    method: QuantMethod,
    metric: str = "concentration",
    grouping: str = "level",
) -> dict[str, list[StatisticRow]]:
    """
    Accuracy (%RE) and percent CV per component, as MultiQuant reports them.

    Groups follow the sample type, or the sample type and concentration level.
    Accuracy compares the mean calculated concentration with the nominal level,
    so it is only filled when the metric is a concentration.
    """
    table: dict[str, list[StatisticRow]] = {}
    for analyte in method.analytes:
        groups: dict[tuple[str, float | None, str], list[float]] = {}
        for row in results:
            if row.analyte != analyte.name:
                continue
            value = _row_metric(row, metric)
            if value is None or not math.isfinite(value):
                continue
            label, nominal = _row_group(row, method, grouping)
            groups.setdefault((label, nominal, row.role), []).append(value)
        rows: list[StatisticRow] = []
        for (label, nominal, role), values in groups.items():
            n = len(values)
            mean = float(np.mean(values)) if n else None
            sd = float(np.std(values, ddof=1)) if n >= 2 else None
            cv = (sd / mean * 100.0) if sd is not None and mean else None
            accuracy = None
            if (
                metric == "concentration" and nominal is not None
                and nominal != 0 and mean is not None
            ):
                accuracy = (mean - nominal) / nominal * 100.0
                if abs(accuracy) < 5e-13:
                    accuracy = 0.0
            rows.append(StatisticRow(
                group=label,
                role=role,
                nominal=nominal,
                n=n,
                mean=mean,
                sd=sd,
                cv=cv,
                accuracy=accuracy,
                unit=method.unit,
            ))
        rows.sort(key=lambda item: (item.role != ROLE_STANDARD, item.group))
        table[analyte.name] = rows
    return table


# --------------------------------------------------------------------- run
def run_method(
    samples: Iterable[MethodSample],
    method: QuantMethod,
    *,
    on_result: Callable[[AnalyteResult], None] | None = None,
    on_progress: Callable[[int, int, MethodSample | None, Analyte | None], None] | None = None,
    on_calibration: Callable[[list[AnalyteResult], dict], None] | None = None,
    cancel=None,
    trace_cache_limit: int = 3,
) -> list[AnalyteResult]:
    """
    Quantify every analyte in every sample, then apply the calibration curves.

    Results stream through ``on_result`` as each analyte finishes; the
    concentrations are filled in at the end, because the curve needs all the
    standards first, and ``on_calibration`` is called with the final rows.
    """
    samples = list(samples)
    total = max(1, len(samples) * len(method.analytes))
    done = 0
    results: list[AnalyteResult] = []
    cache: "OrderedDict[Path, object]" = OrderedDict()
    is_cache: dict = {}

    for sample in samples:
        if cancel is not None and cancel.is_set():
            raise RuntimeError("Method run cancelled.")

        if on_progress is not None:
            on_progress(done, total, sample, None)

        try:
            traces = cache.get(sample.path)
            if traces is None:
                if len(cache) >= max(1, trace_cache_limit):
                    cache.popitem(last=False)
                traces = peak_analysis.read_mzml_traces(str(sample.path))
                cache[sample.path] = traces
                is_cache.clear()  # measurements are per file
        except Exception as err:
            for analyte in method.analytes:
                row = AnalyteResult(
                    sample=sample.name, path=sample.path, role=sample.role,
                    level=sample.level, analyte=analyte.name,
                    channel_label=analyte.channel.label,
                    channel_index=analyte.channel.index,
                    status="error",
                    message=f"Cannot read {sample.path.name}: {err}",
                    found=False,
                )
                results.append(row)
                if on_result is not None:
                    on_result(row)
                done += 1
                if on_progress is not None:
                    on_progress(done, total, sample, analyte)
            continue

        rows = analyse_sample(sample, method, traces, is_cache=is_cache, cancel=cancel)
        for row in rows:
            results.append(row)
            if on_result is not None:
                on_result(row)
            done += 1
            if on_progress is not None:
                on_progress(done, total, sample, method.analyte_named(row.analyte))

    if cancel is not None and cancel.is_set():
        raise RuntimeError("Method run cancelled.")

    fits = apply_calibration(results, method)

    if on_calibration is not None:
        on_calibration(results, fits)
    return results
