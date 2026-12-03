#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Batch analysis for Peak Layer eXtractor.

The GUI runs one sample and one compound at a time.  This module applies the
same window, detection and EMG settings to many sample/compound pairs without
touching the window after every trace.  It deliberately has no tkinter import:
the batch dialog and any future command-line driver can share it.
"""

from __future__ import annotations

import contextlib
import io
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from plx.core import peak_analysis


# A cramped window can pass the thresholds with dozens of noise peaks.  A
# joint fit of 20+ components has 80+ parameters and can take minutes on a
# trace with only a few hundred points, so crowded windows are fitted one
# peak at a time instead.
MAX_JOINT_PEAKS = 8
# A noisy channel can pass the thresholds with dozens of peaks.  Quantitation
# only keeps the largest fitted peak, so fitting more than this many
# candidates only burns time; the tallest ones are kept.
MAX_CANDIDATE_PEAKS = 12


@dataclass(frozen=True)
class BatchTask:
    """One sample/compound pair to analyse."""

    path: Path
    trace_index: int
    trace_label: str
    sample: str
    compound: str


@dataclass(frozen=True)
class BatchSettings:
    """Parameters shared by every task in a batch."""

    start: float | None = None
    end: float | None = None
    smoothing: int | None = None
    lamba: float = 1e10
    prominence_percent: float = 1.0
    height_percent: float = 30.0
    # None means "use the estimate made from this trace".  Sigma and gamma
    # values are multiples of the trace's estimated sigma.
    variation: float | None = None
    sigma_min: float | None = None
    sigma_max: float | None = None
    sigma_center: float | None = None
    gamma_min: float | None = None
    gamma_max: float | None = None
    gamma_center: float | None = None
    fronted: bool = False
    # MultiQuant-style one-peak integration: keep only the tallest peak top in
    # each window. Off by default, so every peak that passed the thresholds is
    # integrated exactly as before.
    single_peak: bool = False


@dataclass
class BatchPeak:
    """One fitted peak in a batch result."""

    retention: float
    area: float
    # fitted apex height and the signal-to-noise ratio derived from it
    height: float = 0.0
    sn: float | None = None


@dataclass
class BatchOutcome:
    """Everything one task produced, including the reason it produced nothing."""

    task: BatchTask
    peaks: list[BatchPeak] = field(default_factory=list)
    status: str = "ok"  # ok | no peaks | error
    message: str = ""


def _select_trace(traces, task: BatchTask):
    """Find the requested chromatogram by label, then fall back to its index."""
    for label, times, values in traces:
        if label == task.trace_label:
            return label, times, values
    if 0 <= task.trace_index < len(traces):
        return traces[task.trace_index]
    if task.trace_label:
        raise ValueError(
            f"Chromatogram “{task.trace_label}” is not present in {task.path.name}."
        )
    raise ValueError(f"{task.path.name} contains no chromatogram at index {task.trace_index}.")


def _crop(times, values, settings: BatchSettings):
    times = np.asarray(times, dtype=float)
    values = np.asarray(values, dtype=float)
    keep = np.isfinite(times) & np.isfinite(values)
    times, values = times[keep], values[keep]

    start = float(times.min()) if settings.start is None and times.size else settings.start
    end = float(times.max()) if settings.end is None and times.size else settings.end
    if start is None or end is None or times.size == 0:
        raise ValueError("The chromatogram has no usable points.")
    if end <= start:
        raise ValueError(
            f"The analysis window ends at {end:g} min, before it starts at {start:g} min."
        )

    mask = (times >= start) & (times <= end)
    if int(mask.sum()) < 5:
        raise ValueError(
            f"Only {int(mask.sum())} point(s) fall between {start:g} and {end:g} min."
        )
    return times[mask], values[mask], float(start), float(end)


def _fit_kwargs(settings: BatchSettings, limits: dict, sigma_unit: float) -> dict:
    """Turn the user's ×σ overrides and each trace's auto estimates into kwargs."""
    def value(key: str) -> float:
        supplied = getattr(settings, key)
        if supplied is None:
            return float(limits[key])
        return float(supplied * sigma_unit)

    variation = settings.variation
    if variation is None:
        variation = float(limits["peak_variation"])

    return dict(
        peak_variation=float(variation),
        sigma_min=value("sigma_min"),
        sigma_max=value("sigma_max"),
        sigma_center=value("sigma_center"),
        gamma_min=value("gamma_min"),
        gamma_max=value("gamma_max"),
        gamma_center=value("gamma_center"),
    )


def process_task(
    task: BatchTask,
    settings: BatchSettings,
    traces=None,
    cancel: threading.Event | None = None,
) -> BatchOutcome:
    """
    Analyse one sample/compound pair.

    ``traces`` may be the result of read_mzml_traces() for task.path, so a
    batch that selects many compounds from one file reads that file once.
    """
    if cancel is not None and cancel.is_set():
        raise RuntimeError("Batch cancelled.")

    try:
        if traces is None:
            traces = peak_analysis.read_mzml_traces(str(task.path))
        _label, raw_times, raw_values = _select_trace(traces, task)
        x, y, start, end = _crop(raw_times, raw_values, settings)
        denoised = peak_analysis.remove_noise(
            y, lamba=settings.lamba, smoothing=settings.smoothing
        )

        tallest = float(np.max(denoised)) if denoised.size else 0.0
        if not np.isfinite(tallest) or tallest <= 0:
            return BatchOutcome(
                task, status="no peaks",
                message="No positive signal after baseline subtraction.",
            )

        peak_times, peak_heights = peak_analysis.find_locations_peaks(
            x, denoised,
            tallest * settings.prominence_percent / 100.0,
            tallest * settings.height_percent / 100.0,
            graph=False,
        )
        if len(peak_times) == 0:
            return BatchOutcome(
                task, status="no peaks",
                message="No peaks passed the current prominence and height.",
            )

        if settings.single_peak and len(peak_times) > 1:
            # one peak per window: the compound is the highest peak top, not a
            # sum of every peak the thresholds let through
            tallest_index = int(np.argmax(peak_heights))
            peak_times = peak_times[tallest_index:tallest_index + 1]
            peak_heights = peak_heights[tallest_index:tallest_index + 1]
        elif len(peak_times) > MAX_CANDIDATE_PEAKS:
            # keep the tallest candidates, still in time order
            keep = np.argsort(peak_heights)[-MAX_CANDIDATE_PEAKS:]
            keep.sort()
            peak_times = peak_times[keep]
            peak_heights = peak_heights[keep]

        limits = peak_analysis.suggest_fit_limits(x, denoised, peak_times)
        sigma_unit = float(limits.get("sigma_center") or 0.0)
        if not np.isfinite(sigma_unit) or sigma_unit <= 0:
            sigma_unit = 1.0
        kwargs = _fit_kwargs(settings, limits, sigma_unit)

        direction = -1 if settings.fronted else 1
        kwargs["gamma_min"] *= direction
        kwargs["gamma_max"] *= direction
        kwargs["gamma_center"] *= direction

        windows = peak_analysis.find_peak_windows(
            x, denoised, peak_times, peak_heights, start, end,
            margin=20 * kwargs["sigma_center"],
        )

        fitted_areas = []
        unfitted = 0
        for locations, heights, bounds in windows:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("Batch cancelled.")
            if len(locations) == 0:
                continue
            mask = (x >= bounds[0]) & (x < bounds[1])
            sub_x, sub_y = x[mask], denoised[mask]
            if sub_x.size < 4:
                unfitted += len(locations)
                continue

            fit_heights = [-h for h in heights] if direction < 0 else heights
            fitted = None
            if len(locations) <= MAX_JOINT_PEAKS:
                try:
                    # model_n_expgaus prints an lmfit report for every fit; a
                    # batch of hundreds of traces should not flood the console.
                    with contextlib.redirect_stdout(io.StringIO()):
                        fitted = peak_analysis.model_n_expgaus(
                            sub_x, sub_y, len(locations), locations, fit_heights,
                            **kwargs
                        )
                except Exception:
                    fitted = None

            if fitted is None or len(fitted) != len(locations):
                fitted = []
                for location, height in zip(locations, fit_heights):
                    try:
                        with contextlib.redirect_stdout(io.StringIO()):
                            single = peak_analysis.model_n_expgaus(
                                sub_x, sub_y, 1, [location], [height], **kwargs
                            )
                    except Exception:
                        single = None
                    if single:
                        fitted += single
                    else:
                        unfitted += 1
            fitted_areas += fitted

        if not fitted_areas:
            return BatchOutcome(
                task, status="error",
                message="No peak in this trace could be fitted.",
            )

        apexes = peak_analysis.n_expgaus_apexes(
            x, len(fitted_areas), fitted_areas
        )
        noise = peak_analysis.noise_level(denoised)
        peaks = []
        for peak, apex in zip(fitted_areas, apexes):
            height = float(apex[1])
            peaks.append(BatchPeak(
                retention=float(apex[0]),
                area=float(peak[4]),
                height=height,
                sn=(height / noise) if noise and height > 0 else None,
            ))

        message = ""
        if unfitted:
            message = f"{unfitted} identified peak(s) could not be fitted."
        return BatchOutcome(
            task, peaks=peaks, status="ok", message=message,
        )
    except Exception as err:
        return BatchOutcome(task, status="error", message=str(err))
