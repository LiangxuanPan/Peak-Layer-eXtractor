"""
Plotly figures for the Peak Layer eXtractor window.

Every chart is built here so the colours and the way a trace is drawn stay the
same from screen to screen. Blue is the signal the analysis runs on, orange is
the fitted model (the peak components are its parts), violet marks the peak
centres, and the trace as acquired stays a recessive grey behind them.

The figures are plain plotly objects, so they carry plotly's own toolbar:
drag to zoom, scroll to zoom, double-click to reset, hover for values.
"""

import numpy as np
import plotly.graph_objects as go

from plx.core import peak_analysis

# chart surface, ink and grid - a light surface so the desktop panel is calm
SURFACE = "#fcfcfb"
GRID = "#e1e0d9"
AXIS = "#c3c2b7"
INK = "#0b0b0b"
INK_MUTED = "#898781"

# series colours (validated as a set: CVD and normal-vision separation)
RAW = "#b0ada4"
SIGNAL = "#2a78d6"
FIT = "#eb6834"
PEAK = "#6250d6"
FIT_FILL = "rgba(235,104,52,0.16)"
FIT_LINE = "rgba(235,104,52,0.55)"

FONT = "Segoe UI, Microsoft YaHei, Helvetica, Arial, sans-serif"

# toolbar settings shared by the embedded panel and the exported html
PLOT_CONFIG = {
    "displaylogo": False,
    "scrollZoom": True,
    "responsive": True,
    "modeBarButtonsToRemove": ["select2d", "lasso2d", "autoScale2d"],
    "toImageButtonOptions": {"format": "png", "scale": 2, "filename": "peak-layer-extractor"},
}


def _base_layout(fig, title, subtitle=None, y_title="Intensity"):
    """Common frame: light surface, recessive grid, crosshair hover."""
    if subtitle:
        title_text = (
            f"<b>{title}</b><br>"
            f"<span style='font-size:12px;color:{INK_MUTED}'>{subtitle}</span>"
        )
    else:
        title_text = f"<b>{title}</b>"

    fig.update_layout(
        template="plotly_white",
        paper_bgcolor=SURFACE,
        plot_bgcolor=SURFACE,
        # the legend is bottom-anchored to the plot area and grows upward, so
        # the top margin has to hold the title, the subtitle and two legend
        # rows; a smaller margin makes the second row print over the subtitle
        margin=dict(l=68, r=24, t=102 if subtitle else 84, b=52),
        font=dict(family=FONT, size=13, color=INK),
        # no explicit y: plotly then places the title in the top margin, which
        # keeps it inside the panel however short the window gets
        title=dict(text=title_text, x=0.008, xanchor="left", font=dict(size=18)),
        xaxis=dict(
            title="Time (min)",
            gridcolor=GRID,
            zeroline=False,
            showline=True,
            linecolor=AXIS,
            ticks="outside",
            tickcolor=AXIS,
            tickfont=dict(color=INK_MUTED),
            showspikes=True,
            spikemode="across",
            spikesnap="cursor",
            spikedash="dot",
            spikethickness=1,
            spikecolor=AXIS,
            hoverformat=".2f",
        ),
        yaxis=dict(
            title=y_title,
            gridcolor=GRID,
            zeroline=False,
            showline=False,
            ticks="outside",
            tickcolor=AXIS,
            tickfont=dict(color=INK_MUTED),
            hoverformat=".4g",
            # large intensities are written 1.2e+06, not 1.2M or 1.2K: the
            # displayed value always stays in base units
            exponentformat="e",
        ),
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.0,
            xanchor="right",
            x=1.0,
            bgcolor="rgba(0,0,0,0)",
            font=dict(size=11, color=INK_MUTED),
            itemwidth=30,
            tracegroupgap=6,
        ),
        hovermode="x unified",
        dragmode="zoom",
    )
    return fig


def _raw_trace(time, raw):
    return go.Scatter(
        x=time,
        y=raw,
        name="Raw chromatogram",
        mode="lines",
        line=dict(color=RAW, width=1.5),
        hovertemplate="Raw %{y:.4g}<extra></extra>",
    )


def _signal_trace(time, signal):
    return go.Scatter(
        x=time,
        y=signal,
        name="Signal (denoised)",
        mode="lines",
        line=dict(color=SIGNAL, width=2),
        hovertemplate="Signal %{y:.4g}<extra></extra>",
    )


def trace_figure(time, signal, title, subtitle=None):
    """The trace as loaded, before any analysis window is applied."""
    fig = go.Figure()
    fig.add_trace(_raw_trace(time, signal))
    _base_layout(fig, title, subtitle)
    return fig


def signal_figure(time, raw, signal, title, subtitle=None):
    """Acquired trace with the denoised signal the peak search runs on."""
    fig = go.Figure()
    fig.add_trace(_raw_trace(time, raw))
    fig.add_trace(_signal_trace(time, signal))
    _base_layout(fig, title, subtitle)
    return fig


def peaks_figure(time, raw, signal, peak_times, peak_heights, title, subtitle=None):
    """Denoised signal with the centres that passed the detection thresholds."""
    fig = signal_figure(time, raw, signal, title, subtitle)
    fig.add_trace(
        go.Scatter(
            x=peak_times,
            y=peak_heights,
            name="Peak centre",
            mode="markers",
            marker=dict(color=PEAK, size=10, symbol="diamond", line=dict(color=SURFACE, width=2)),
            hovertemplate="Peak at %{x:.2f} min<br>Signal %{y:.4g}<extra></extra>",
        )
    )
    return fig


def fit_figure(time, raw, signal, areas, title, subtitle=None, show_labels=True):
    """
    Acquired trace, denoised signal and the exponential-gaussian model fitted
    over it. Each component of the model is drawn as its own filled peak, taken
    from the same curves that make up the fitted model.
    """
    fig = signal_figure(time, raw, signal, title, subtitle)
    if not areas:
        return fig

    sig_x, best_fit, comps = peak_analysis.n_expgaus_curves(time, len(areas), areas)

    for n in sorted(comps):
        first, last, comp = comps[n]
        fig.add_trace(
            go.Scatter(
                x=sig_x[first:last],
                y=comp,
                name="Peak components",
                legendgroup="components",
                showlegend=(n == min(comps)),
                mode="lines",
                line=dict(color=FIT_LINE, width=1, dash="dash"),
                fill="tozeroy",
                fillcolor=FIT_FILL,
                hoverinfo="skip",
            )
        )

    fig.add_trace(
        go.Scatter(
            x=sig_x,
            y=best_fit,
            name="Fitted model",
            mode="lines",
            line=dict(color=FIT, width=2),
            hovertemplate="Fit %{y:.4g}<extra></extra>",
        )
    )

    # the marker goes on the top of the fitted peak, which is what a reader
    # takes for the peak position, not on the fitted center parameter
    tops = peak_analysis.n_expgaus_apexes(time, len(areas), areas)
    fig.add_trace(
        go.Scatter(
            x=[top[0] for top in tops],
            y=[top[1] for top in tops],
            name="Peak centre",
            mode="markers",
            marker=dict(color=PEAK, size=10, symbol="diamond", line=dict(color=SURFACE, width=2)),
            hovertemplate="Peak at %{x:.3f} min<extra></extra>",
        )
    )

    if show_labels:
        for n in sorted(comps):
            fig.add_annotation(
                x=tops[n][0],
                y=tops[n][1],
                text=f"{tops[n][0]:.2f}",
                showarrow=False,
                yshift=12,
                font=dict(size=10, color=INK_MUTED),
            )

    return fig


def _origin_range(values, fallback=1.0):
    """
    A plot range that starts at the origin for non-negative data.

    A standard curve is read against the axes it was drawn on: the line is
    expected to pass close to (0, 0), so the frame has to show the origin
    even when every standard sits far from it. Negative data (a QC below the
    lowest level, a negative response) keep the origin inside the range
    instead of at its edge.
    """
    finite = [value for value in values if value is not None]
    if not finite:
        return [0.0, fallback]
    lo, hi = min(finite), max(finite)
    if lo < 0:
        span = max(hi - lo, abs(hi), abs(lo), fallback)
        return [lo - span * 0.05, hi + span * 0.05]
    if hi <= 0:
        return [0.0, fallback]
    return [0.0, hi * 1.06]


def calibration_figure(
    points,
    fit,
    title,
    unit="",
    *,
    show_qcs=True,
    show_legend=True,
    response_label="Area ratio",
):
    """
    The MultiQuant calibration curve: nominal concentration on x, the
    analytical response (area ratio) on y, with the fitted line.

    ``points`` are dicts with ``concentration``, ``response``, ``role``,
    ``sample`` and ``used``; standards kept out of the curve are drawn open
    and grey, QCs are drawn apart from the standard levels.
    """
    fig = go.Figure()

    standards = [p for p in points if p.get("role") == "standard"]
    used = [p for p in standards if p.get("used", True)]
    dropped = [p for p in standards if not p.get("used", True)]

    if used:
        fig.add_trace(go.Scatter(
            x=[p["concentration"] for p in used],
            y=[p["response"] for p in used],
            name="Standards",
            mode="markers",
            marker=dict(
                color=SIGNAL, size=11, symbol="circle",
                line=dict(color=SURFACE, width=2),
            ),
            customdata=[p["sample"] for p in used],
            hovertemplate=(
                "%{customdata}<br>%{x:.4g} → %{y:.4g}<extra>Standard</extra>"
            ),
        ))

    if dropped:
        fig.add_trace(go.Scatter(
            x=[p["concentration"] for p in dropped],
            y=[p["response"] for p in dropped],
            name="Excluded standard",
            mode="markers",
            marker=dict(
                color="rgba(0,0,0,0)", size=11, symbol="circle",
                line=dict(color=INK_MUTED, width=1.5),
            ),
            customdata=[p["sample"] for p in dropped],
            hovertemplate=(
                "%{customdata}<br>%{x:.4g} → %{y:.4g}<extra>Excluded</extra>"
            ),
        ))

    qcs = [p for p in points if p.get("role") == "qc"]
    if show_qcs and qcs:
        fig.add_trace(go.Scatter(
            x=[p["concentration"] for p in qcs],
            y=[p["response"] for p in qcs],
            name="QCs",
            mode="markers",
            marker=dict(
                color=PEAK, size=11, symbol="diamond",
                line=dict(color=SURFACE, width=2),
            ),
            customdata=[p["sample"] for p in qcs],
            hovertemplate=(
                "%{customdata}<br>%{x:.4g} → %{y:.4g}<extra>QC</extra>"
            ),
        ))

    curve_y = []
    if fit is not None and standards:
        xs = [p["concentration"] for p in standards if p.get("concentration") is not None]
        if xs:
            lo, hi = min(xs), max(xs)
            if hi <= lo:
                hi = lo + 1.0
            # a nonlinear model needs more than the two end points to draw
            line_x = np.linspace(lo, hi, 160)
            line_y = fit.predict(line_x)
            curve_y = [
                float(value) for value in line_y if np.isfinite(value)
            ]
            fig.add_trace(go.Scatter(
                x=line_x,
                y=line_y,
                name="Fitted curve",
                mode="lines",
                line=dict(color=FIT, width=2),
                hovertemplate="Fit %{y:.4g}<extra></extra>",
            ))

    subtitle = (
        f"{fit.equation}   ·   r² = {fit.r2:.4f}   ·   n = {fit.n}"
        if fit is not None else "No calibration curve: mark standards and levels."
    )
    fig = _base_layout(fig, title, subtitle, y_title=response_label)

    # The calibration view is a coordinate system, not a trace: both axis
    # lines are drawn and both ranges start at zero, so the origin is always
    # on screen and the fitted line can be read against it.
    #
    # Hover is "closest" rather than the x-unified mode the chromatograms use:
    # the mouse picks the nearest point in both x and y, and the crosshair
    # marks the cursor on both axes. In x-unified mode every standard at a
    # given concentration is highlighted no matter where the pointer is
    # vertically, which is exactly what a scatter plot must not do.
    fig.update_layout(hovermode="closest", hoverdistance=-1, spikedistance=-1)
    fig.update_xaxes(
        title=f"Nominal concentration{(' (' + unit + ')') if unit else ''}",
        range=_origin_range(p["concentration"] for p in points),
        zeroline=True,
        zerolinecolor=AXIS,
        zerolinewidth=1,
        showline=True,
        linecolor=AXIS,
        showspikes=True,
        spikemode="across",
        spikesnap="cursor",
        spikedash="dot",
        spikethickness=1,
        spikecolor=AXIS,
    )
    fig.update_yaxes(
        title=response_label,
        range=_origin_range(
            [p["response"] for p in points] + curve_y
        ),
        zeroline=True,
        zerolinecolor=AXIS,
        zerolinewidth=1,
        showline=True,
        linecolor=AXIS,
        showspikes=True,
        spikemode="across",
        spikesnap="cursor",
        spikedash="dot",
        spikethickness=1,
        spikecolor=AXIS,
    )
    if not show_legend:
        fig.update_layout(showlegend=False)
    return fig
