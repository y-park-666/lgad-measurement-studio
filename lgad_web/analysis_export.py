"""Standalone, reproducible plots from the same analysis response used by the UI."""
from __future__ import annotations

import io
import math
import textwrap
import threading


_PLOT_LOCK = threading.Lock()
_MICROAMPS_PER_AMP = 1e6
_COLORS = ("#39ff7a", "#83e6ec", "#c7ff68", "#ad9cf3", "#ffcb78", "#65cda7", "#e4acda", "#8cb3ff", "#bde8c9", "#d4db93", "#77e8c1", "#f19b9f")
_CHARTS = {
    "iv": ("I–V overlay", "Current (µA)"),
    "k": ("Normalized derivative diagnostic", "k = (d|I|/dV) · V/|I|"),
    "tracking": ("SMU voltage readback", "Measured reverse bias −Vsmu (V)"),
    "cv": ("C–V overlay", "Capacitance (pF)"),
    "inverse_c2": ("Inverse capacitance squared", "1/C² (pF⁻²)"),
    "cv_dual": ("C–V and inverse capacitance squared", "Capacitance (pF)"),
    "vgl_profiles": ("Row / column effective Vgl profiles", "Effective group |Vgl| (V)"),
    "vgl_distribution": ("Vgl distributions by measurement scope", "Measured targets"),
    "vgl_projection": ("Row / column Vgl projection · MODEL ESTIMATE", ""),
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _color(label):
    # Same stable label hash and palette as the browser, independent of selection.
    code = 0
    for char in label:
        code = (code * 31 + ord(char)) & 0xffffffff
    if code >= 0x80000000:
        code -= 0x100000000
    return _COLORS[abs(code) % len(_COLORS)]


def _identity(trace):
    return trace.get("kind"), trace.get("selection_mode"), trace.get("label")


def _series(trace, chart, current_channel, log_y):
    """Preserve acquisition order and explicit branch gaps, including missing readings."""
    x, y = [], []
    branch = None
    for point in trace.get("points", []):
        next_branch = (point.get("branch"), point.get("sweep_leg"))
        if branch is not None and next_branch != branch:
            x.append(float("nan"))
            y.append(float("nan"))
        branch = next_branch
        vx = point.get("voltage")
        if chart == "tracking":
            command, measured = point.get("voltage_command"), point.get("voltage_measured")
            polarity = trace.get("voltage_polarity", -1)
            vx = polarity * command if _finite(command) else None
            vy = polarity * measured if _finite(measured) else None
        elif chart == "k":
            vy = point.get("k_factor")
        elif chart in ("cv", "cv_dual", "inverse_c2"):
            capacitance = point.get("capacitance")
            if not _finite(capacitance) or (chart == "inverse_c2" and capacitance <= 0):
                vy = None
            else:
                vy = capacitance * 1e12 if chart in ("cv", "cv_dual") else 1 / (capacitance * 1e12) ** 2
        else:
            current = point.get("current_" + current_channel)
            vy = current * _MICROAMPS_PER_AMP if _finite(current) else None
            if log_y and _finite(vx):
                vx = abs(vx)
        if log_y and chart != "tracking" and _finite(vy):
            vy = (abs(vy) if vy else None) if chart == "iv" else (vy if vy > 0 else None)
        x.append(vx if _finite(vx) else float("nan"))
        y.append(vy if _finite(vy) else float("nan"))
    return x, y


def _log_iv_bias_ticks(max_bias):
    limit = max_bias or 1
    approximate_step = limit / 5
    magnitude = 10 ** math.floor(math.log10(approximate_step))
    step = next(factor * magnitude for factor in (1, 2, 2.5, 5, 10)
                if factor * magnitude >= approximate_step)
    return [index * step for index in range(math.ceil(limit / step) + 1)]


def render_chart(result, output_format="png", *, chart="iv", log_y=True):
    if output_format not in ("png", "svg") or chart not in _CHARTS:
        raise ValueError("Choose a supported chart and PNG or SVG export.")
    if not isinstance(log_y, bool):
        raise ValueError("log_y must be true or false.")
    if chart.startswith("vgl_"):
        return _render_vgl(result, output_format, chart)
    settings = result.get("settings", {})
    selected = settings.get("selected_targets")
    selected = None if selected is None else set(selected)
    primary = [trace for trace in result.get("traces", []) if selected is None or trace.get("label") in selected]
    groups = [(result.get("session", {}), primary, False)]
    comparison = result.get("comparison")
    if comparison:
        identities = {_identity(trace) for trace in primary}
        matched = [trace for trace in comparison.get("traces", []) if _identity(trace) in identities]
        groups.append((comparison.get("session", {}), matched, True))
    labels = list(dict.fromkeys(trace["label"] for trace in primary))
    if not labels:
        raise ValueError("Select at least one available trace to export.")
    # pyplot is never imported: figures are independent of a desktop display.
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib import rc_context
    from matplotlib.ticker import FuncFormatter, LogLocator

    with _PLOT_LOCK, rc_context({"font.family": "DejaVu Sans", "svg.fonttype": "none"}):
        figure = Figure(figsize=(12, 7.5), dpi=150, facecolor="#050d09")
        figure.subplots_adjust(left=.085, right=.985, bottom=.20, top=.88)
        FigureCanvasAgg(figure)
        axis = figure.add_subplot(111, facecolor="#08130d")
        inverse_axis = axis.twinx() if chart == "cv_dual" else None
        if inverse_axis is not None:
            figure.subplots_adjust(right=.90)
            inverse_axis.tick_params(colors="#a5cbdf")
            inverse_axis.set_ylabel("1/C² (pF⁻²) · dashed", color="#a5cbdf", labelpad=10)
        axis.tick_params(colors="#b6cfc0")
        for spine in axis.spines.values():
            spine.set_color("#28583b")
        axis.grid(True, which="major", color="#245037", alpha=.6, linewidth=.6)
        axis.grid(True, which="minor", color="#163323", alpha=.5, linewidth=.4)
        current_channel = settings.get("current_channel", "smu")
        any_data = False
        max_bias = 0
        color_by_label = {label: _color(label) for label in labels}
        for session, traces, is_comparison in groups:
            source_name = session.get("sensor_name", "Source")
            for trace in traces:
                label = trace.get("label")
                if label not in color_by_label:
                    continue
                x, y = _series(trace, chart, current_channel, log_y)
                if not any(_finite(vx) and _finite(vy) for vx, vy in zip(x, y)):
                    continue
                any_data = True
                max_bias = max(max_bias, max((vx for vx in x if _finite(vx)), default=0))
                axis.plot(x, y, color=color_by_label[label], linewidth=1.1,
                          linestyle="--" if is_comparison else "-", alpha=.85,
                          label=f"{label} · {source_name}" + (" [comparison]" if is_comparison else ""))
                if inverse_axis is not None:
                    ix, iy = _series(trace, "inverse_c2", current_channel, False)
                    inverse_axis.plot(ix, iy, color=color_by_label[label], linewidth=.9,
                                      linestyle=":" if is_comparison else "--", alpha=.7)
        if not any_data:
            raise ValueError("This chart has no valid readings for the selected traces and settings.")
        title, y_label = _CHARTS[chart]
        if chart == "iv":
            y_label = f"{'Absolute ' if log_y else 'Signed '}current, {current_channel.upper()} (µA)"
            threshold = settings.get("threshold_current")
            if _finite(threshold) and threshold > 0:
                axis.axhline(threshold * _MICROAMPS_PER_AMP, color="#ffd479", linestyle=":", alpha=.8, linewidth=.9)
        elif chart == "k":
            threshold = settings.get("k_threshold")
            if _finite(threshold):
                axis.axhline(threshold, color="#ffd479", linestyle=":", linewidth=.9)
        elif chart == "tracking":
            axis.plot([0, max_bias], [0, max_bias], linestyle=":", color="#d0dfd5", linewidth=.9, label="Ideal readback")
        bias_source = "measured readback where available" if settings.get("voltage_axis") == "measured" else "commanded voltage"
        x_label = f"Bias (V) · {bias_source}"
        if chart == "tracking":
            x_label = "Requested bias (V) · recorded polarity convention"
        elif chart == "iv" and log_y:
            bias_source = "measured with command fallback" if settings.get("voltage_axis") == "measured" else "commanded"
            x_label = f"|Bias voltage| (V) · {bias_source}"
        axis.set_xlabel(x_label, color="#d4f5df", labelpad=10)
        axis.set_ylabel(y_label, color="#d4f5df", labelpad=10)
        if log_y and chart != "tracking":
            axis.set_yscale("log")
        if chart == "iv" and log_y:
            x_ticks = _log_iv_bias_ticks(max_bias)
            axis.set_xticks(x_ticks)
            axis.set_xlim(0, x_ticks[-1])
            axis.yaxis.set_major_locator(LogLocator(base=10, subs=(1.0,), numticks=9))
            axis.yaxis.set_major_formatter(FuncFormatter(
                lambda value, _: f"1e{round(math.log10(value)):+d}" if value > 0 else ""
            ))
        simulation = any(session.get("simulation") for session, _, _ in groups)
        figure.suptitle(title + (" · SIMULATION INCLUDED" if simulation else ""), color="#75ffaa", fontsize=16)
        sensor_name = str(result.get("session", {}).get("sensor_name", "LGAD"))
        axis.set_title(sensor_name + f" · {settings.get('sweep_branch', 'outward')} sweep", color="#abc9b7", fontsize=10)
        count = sum(len(traces) for _, traces, _ in groups)
        if len(labels) <= 16:
            legend = axis.legend(fontsize=7, ncol=2 if len(labels) > 6 else 1, facecolor="#0d2115", edgecolor="#28583b", labelcolor="#d4f5df")
            legend.set_in_layout(True)
        else:
            axis.text(.01, .98, f"{len(labels)} selected targets / {count} available traces\nSolid: primary · dashed: comparison", transform=axis.transAxes, va="top", color="#cce6d6", fontsize=8)
        provenance = [f"Primary: {result.get('session', {}).get('relative_path', sensor_name)}"]
        if comparison:
            provenance.append(f"Comparison: {comparison.get('session', {}).get('relative_path', 'comparison')}")
        if chart in ("cv", "cv_dual", "inverse_c2"):
            provenance += ["Capacitance preserved in F; display uses pF and pF^-2. Bias source retained from the saved measurements.",
                           "Three-line depletion intersections: Vgl first, Vfd second. Group curves represent aggregate targets.",
                           "Torino QC-TS reference: 30b52a1 · independent KNU implementation · raw source files preserved"]
        else:
            provenance += [f"Reference bias {settings.get('reference_voltage', 200):g} V · Current threshold {settings.get('threshold_current', 1e-6):g} A · k threshold {settings.get('k_threshold', 20):g} / minimum bias {settings.get('k_min_voltage', 100):g} V",
                           "Threshold / k candidates are diagnostics, not confirmed breakdown. Raw source files preserved.",
                           "Torino ETL QAQC reference: 98653e1 · independent KNU implementation"]
        figure.text(.02, .018, "\n".join(textwrap.fill(line, 170) for line in provenance), color="#94b5a1", fontsize=7)
        stream = io.BytesIO()
        figure.savefig(stream, format=output_format, facecolor=figure.get_facecolor(), metadata={"Creator": "LGAD Measurement Studio"})
        return stream.getvalue()


def _render_vgl(result, output_format, chart):
    """Export group observations separately from an explicitly assumed projection."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib import rc_context

    analysis = result.get("cv_analysis") or {}
    selected = result.get("settings", {}).get("selected_targets")
    selected = None if selected is None else set(selected)
    groups = [(name, [entry for entry in analysis.get(key, [])
                      if _finite(entry.get("vgl")) and (selected is None or entry.get("label") in selected)])
              for name, key in (("Rows", "rows"), ("Columns", "columns"), ("Individual pads", "pixels"), ("Single pads", "single"))]
    if not any(entries for _, entries in groups):
        raise ValueError("No fitted C–V targets are available for this export selection.")
    with _PLOT_LOCK, rc_context({"font.family": "DejaVu Sans", "svg.fonttype": "none"}):
        figure = Figure(figsize=(12, 7.5), dpi=150, facecolor="#050d09")
        FigureCanvasAgg(figure)
        figure.subplots_adjust(left=.09, right=.91, bottom=.22, top=.86, hspace=.7)
        def style(axis):
            axis.set_facecolor("#08130d")
            axis.tick_params(colors="#b6cfc0")
            for spine in axis.spines.values():
                spine.set_color("#28583b")
            axis.grid(True, color="#245037", alpha=.5, linewidth=.5)
            axis.set_axisbelow(True)
            return axis
        note = "Row / column values are fitted effective group Vgl, not individual-pad observations."
        if chart == "vgl_profiles":
            available = [(name, entries) for name, entries in groups if entries]
            for index, (name, entries) in enumerate(available):
                axis = style(figure.add_subplot(len(available), 1, index + 1))
                indices = [entry.get("axis_index", entry.get("target")) for entry in entries]
                indexed = name in ("Rows", "Columns") and all(isinstance(i, int) and 0 <= i < 16 for i in indices)
                positions = list(range(16)) if indexed else list(range(len(entries)))
                values = [float("nan")] * len(positions) if indexed else [entry["vgl"] for entry in entries]
                if indexed:
                    for entry, position in zip(entries, indices):
                        values[position] = entry["vgl"]
                axis.plot(positions, values, ".-", color=_COLORS[index], linewidth=.8)
                flagged = [(indices[i] if indexed else i, e["vgl"]) for i, e in enumerate(entries) if e.get("status") != "valid"]
                if flagged:
                    axis.scatter([v[0] for v in flagged], [v[1] for v in flagged], marker="x", color="#ffcb78", s=35, label="Provisional / flagged")
                    axis.legend(fontsize=7, facecolor="#0d2115", labelcolor="#d4f5df", edgecolor="#28583b")
                tick_labels = ([f"Row {chr(65+i)}" if name == "Rows" else f"Col {i:02d}" for i in positions]
                               if indexed else [e.get("label", "?") for e in entries])
                axis.set_xticks(positions, tick_labels, rotation=30 if len(positions) > 8 else 0, fontsize=7)
                axis.set_ylabel("|Vgl| (V)", color="#d4f5df")
                axis.set_title(name, color="#abc9b7", fontsize=10)
        elif chart == "vgl_distribution":
            available = [(name, entries) for name, entries in groups if entries]
            for index, (name, entries) in enumerate(available):
                axis = style(figure.add_subplot(1, len(available), index + 1))
                values = [entry["vgl"] for entry in entries]
                axis.hist(values, bins=min(12, max(3, math.ceil(math.sqrt(len(values))))), color=_COLORS[index], alpha=.75, edgecolor="#28583b")
                axis.set_title(f"{name} · n={len(values)}", color="#abc9b7", fontsize=10)
                axis.set_xlabel("|Vgl| (V)", color="#d4f5df")
                axis.set_ylabel("Fitted targets", color="#d4f5df")
            note += " Provisional values are included and retain their flags in the CSV export."
        else:
            projection = analysis.get("projection") or {}
            cells = projection.get("values") or []
            if not cells:
                raise ValueError("A projection needs both row and column fits. No individual-pad values are inferred from missing data.")
            grid = [[float("nan")] * 16 for _ in range(16)]
            row_entries = {entry.get("target"): entry for entry in groups[0][1]}
            col_entries = {entry.get("target"): entry for entry in groups[1][1]}
            for cell in cells:
                row, col, value = cell.get("row"), cell.get("column"), cell.get("value")
                if isinstance(row, int) and isinstance(col, int) and 0 <= row < 16 and 0 <= col < 16 and _finite(value) and row in row_entries and col in col_entries:
                    grid[row][col] = value
            if not any(_finite(value) for row in grid for value in row):
                raise ValueError("Select matching row and column targets for the projection export.")
            axis = style(figure.add_subplot(111))
            colormap = __import__("matplotlib").colormaps["viridis"].with_extremes(bad="#183021")
            artist = axis.imshow(grid, cmap=colormap, interpolation="nearest", aspect="equal")
            axis.grid(False)
            axis.set_xticks(range(16), [f"{i:02d}" for i in range(16)])
            axis.set_yticks(range(16), [chr(65+i) for i in range(16)])
            axis.set_xlabel("Column", color="#d4f5df")
            axis.set_ylabel("Row", color="#d4f5df")
            colorbar = figure.colorbar(artist, ax=axis, fraction=.04, pad=.035)
            colorbar.set_label("Model projection (V)", color="#d4f5df")
            colorbar.ax.tick_params(colors="#b6cfc0")
            note = str(projection.get("warning") or "MODEL ESTIMATE: additive row / column Vgl projection. Not a measured individual-pad Vgl map.")
        simulation = result.get("session", {}).get("simulation") is True or any(
            entry.get("simulation") is True for _, entries in groups for entry in entries)
        figure.suptitle(_CHARTS[chart][0] + (" · SIMULATION" if simulation else ""), color="#75ffaa", fontsize=15)
        figure.text(.5, .91, str(result.get("session", {}).get("sensor_name", "LGAD")), ha="center", color="#abc9b7", fontsize=10)
        lines = [note, f"Source: {result.get('session', {}).get('relative_path', '')}",
                 "Method: three linear fits on 1/C². Vgl = first intersection; Vfd = second intersection. Fit flags remain available in CSV.",
                 "Torino QC-TS reference: 30b52a1 · independent KNU implementation · raw acquisition files preserved"]
        figure.text(.025, .025, "\n".join(textwrap.fill(line, 170) for line in lines), color="#94b5a1", fontsize=7)
        output = io.BytesIO()
        figure.savefig(output, format=output_format, facecolor=figure.get_facecolor(), metadata={"Creator": "LGAD Measurement Studio"})
        return output.getvalue()
