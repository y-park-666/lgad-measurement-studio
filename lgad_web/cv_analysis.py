"""Offline depletion-voltage candidates from three straight lines on 1/C².

The fitting idea follows the Torino QC-TS notebooks and the supplied QC slides.
This implementation preserves data gaps and reports diagnostic candidates; it
does not turn aggregate row/column curves into observed individual PAD values.
No acquisition modules or optional scientific libraries are imported here.
"""
from __future__ import annotations

import math
import statistics


METHOD = "Three unweighted linear fits on 1/C²; first intersection Vgl, second intersection Vfd"
PROJECTION_WARNING = (
    "This is an additive contrast estimate from aggregate row/column Vgl candidates, "
    "not 256 measured PAD depletion voltages. It assumes additive spatial voltage shifts; "
    "aggregate C(V) does not uniquely determine individual PAD Vgl or satisfy individual-PAD QC coverage."
)


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def validate_windows(value):
    """Three disjoint, ordered magnitude-voltage intervals, or automatic mode."""
    if value is None or value == []:
        return None
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError("C–V fitting needs three voltage windows, each [minimum, maximum], or automatic mode.")
    result = []
    for window in value:
        if not isinstance(window, list) or len(window) != 2 or any(isinstance(v, bool) for v in window):
            raise ValueError("Each C–V fit window must contain two finite positive-bias magnitudes.")
        low, high = (_number(v) for v in window)
        if low is None or high is None or not 0 <= low < high <= 10000:
            raise ValueError("C–V fit windows must satisfy 0 ≤ minimum < maximum ≤ 10000 V.")
        if result and low <= result[-1][1]:
            raise ValueError("C–V fit windows must be ordered and must not overlap.")
        result.append([low, high])
    return result


def _line(points, name):
    if len(points) < 3:
        return None
    xs, ys = zip(*points)
    xbar, ybar = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - xbar) ** 2 for x in xs)
    if sxx <= 0:
        return None
    slope = sum((x - xbar) * (y - ybar) for x, y in points) / sxx
    intercept = ybar - slope * xbar
    residual = sum((y - slope * x - intercept) ** 2 for x, y in points)
    total = sum((y - ybar) ** 2 for y in ys)
    r2 = max(-1e12, 1 - residual / total) if total > 0 else (1.0 if residual <= 1e-24 else 0.0)
    return {"name": name, "min": min(xs), "max": max(xs), "count": len(points),
            "slope": slope, "intercept": intercept, "r2": r2, "rmse": math.sqrt(residual / len(points)),
            "points": [{"voltage": x, "inverse_c2": y} for x, y in points]}


def _intersection(left, right):
    denominator = left["slope"] - right["slope"]
    scale = max(abs(left["slope"]), abs(right["slope"]), 1e-300)
    if abs(denominator) <= scale * 1e-8:
        return None
    result = (right["intercept"] - left["intercept"]) / denominator
    return result if math.isfinite(result) else None


def _solve(windows):
    fits = [_line(window, name) for window, name in zip(windows, ("gain_layer", "bulk", "tail"))]
    if any(fit is None for fit in fits):
        return None
    vgl, vfd = _intersection(fits[0], fits[1]), _intersection(fits[1], fits[2])
    if vgl is None or vfd is None:
        return None
    return fits, vgl, vfd


def _auto_windows(points):
    """Find the principal rising transition, then use broad baseline/tail fits.

    The half-peak-slope middle-window rule is the QC-TS notebook's concept.
    Baseline/tail offsets scale with available coverage rather than imposing its
    product-specific 15–45 / 45–55 / >55 V ranges on every sensor.
    """
    if len(points) < 9:
        return None
    xs, ys = zip(*points)
    span = xs[-1] - xs[0]
    if span <= 0:
        return None
    width = max(3, len(points) // 5)
    baseline, plateau = statistics.median(ys[:width]), statistics.median(ys[-width:])
    if plateau <= baseline:
        return None
    halfway = baseline + .5 * (plateau - baseline)
    crossings = [i for i in range(len(points) - 1) if ys[i] <= halfway <= ys[i + 1] and xs[i + 1] > xs[i]]
    if not crossings:
        return None
    center = (xs[crossings[0]] + xs[crossings[0] + 1]) / 2
    slopes = [(ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) for i in range(len(points) - 1)]
    candidates = [i for i in range(3, len(slopes) - 3)
                  if abs((xs[i] + xs[i + 1]) / 2 - center) <= .1 * span and slopes[i] > 0]
    if not candidates:
        return None
    peak = max(candidates, key=lambda i: slopes[i])
    start, end = peak, peak + 1
    while start > 3 and slopes[start - 1] >= .5 * slopes[peak]:
        start -= 1
    while end < len(points) - 4 and slopes[end] >= .5 * slopes[peak]:
        end += 1
    # Three distinct points are the minimum for a meaningful line diagnostic.
    if end - start + 1 < 3:
        if start > 3:
            start -= 1
        else:
            end += 1
    center = (xs[peak] + xs[peak + 1]) / 2
    low = [p for p in points[:start] if xs[0] + .25 * span <= p[0] <= center - .08 * span]
    high = [p for p in points[end + 1:] if p[0] >= center + .08 * span]
    if len(low) < 3:
        low = points[:start]
    if len(high) < 3:
        high = points[end + 1:]
    if len(low) < 3 or len(high) < 3:
        return None
    return [low, points[start:end + 1], high], peak, start, end


def fit_depletion(points, windows=None, min_r2=.95):
    """Fit one already-selected sweep leg without sorting, gap filling or abs(C).

    Positive bias magnitudes are used only for the fit axis. Nonpositive C and
    recorded nonpositive parallel resistance are excluded and break continuity.
    Missing Rp is retained as unknown rather than invented or treated as zero.
    """
    empty = {"method": METHOD, "vgl": None, "vfd": None, "vbulk": None,
             "status": "unavailable", "flags": [], "windows": [], "fit_window_sensitivity": None,
             "point_count": 0, "excluded_count": 0, "fit_mode": "manual" if windows else "auto"}
    flags, blocks, current = [], [], []
    excluded = 0
    negative_r = 0
    unknown_r = 0
    nonmonotonic = False
    direction = None
    previous = None
    for point in points:
        x = _number(point.get("voltage"))
        c, r = _number(point.get("capacitance")), _number(point.get("resistance"))
        if r is None:
            unknown_r += 1
        invalid_r = r is not None and r <= 0
        if invalid_r:
            negative_r += 1
        if x is None or c is None or c <= 1e-24 or invalid_r:
            excluded += 1
            if current:
                blocks.append(current)
                current = []
            previous = None
            continue
        x = abs(x)
        y = (1 / (c * 1e12)) ** 2
        if not math.isfinite(y):
            excluded += 1
            if current:
                blocks.append(current)
                current = []
            previous = None
            continue
        if previous is not None:
            difference = x - previous
            this_direction = 1 if difference > 1e-9 else -1 if difference < -1e-9 else 0
            if not this_direction or (direction is not None and this_direction != direction):
                nonmonotonic = True
                if current:
                    blocks.append(current)
                    current = []
            elif direction is None:
                direction = this_direction
        current.append((x, y))
        previous = x
    if current:
        blocks.append(current)
    if negative_r:
        flags.append(f"Excluded {negative_r} nonpositive Rp reading(s); parallel-model validity needs review.")
    if excluded:
        flags.append(f"Excluded {excluded} invalid C/Rp/voltage reading(s); fitting does not bridge their gaps.")
    if unknown_r:
        flags.append("Parallel resistance is missing for some samples; Cp–Rp validity is not verified.")
    if nonmonotonic:
        flags.append("Repeated or non-monotonic magnitude voltage split the fit into contiguous blocks.")
    # Reversing an entire strictly decreasing return leg changes no adjacency.
    blocks = [list(reversed(block)) if len(block) > 1 and block[0][0] > block[-1][0] else block for block in blocks]
    empty.update(flags=flags, point_count=sum(map(len, blocks)), excluded_count=excluded)
    if not blocks:
        empty["flags"] = flags + ["No positive-capacitance, valid-resistance samples are available."]
        return empty
    block = max(blocks, key=lambda b: (len(b), b[-1][0] - b[0][0]))
    if windows:
        chosen = [[p for p in block if low <= p[0] <= high] for low, high in windows]
        # One contiguous block must cover all three user-specified windows.
        if any(len(window) < 3 for window in chosen):
            empty["flags"] = flags + ["Each fit window needs at least three contiguous valid samples on the selected sweep leg."]
            return empty
        selection = chosen
        middle_start = block.index(chosen[1][0])
        middle_end = block.index(chosen[1][-1])
    else:
        automatic = _auto_windows(block)
        if automatic is None:
            empty["flags"] = flags + ["Insufficient contiguous baseline, rising transition and tail coverage for three-line fitting."]
            return empty
        selection, _peak, middle_start, middle_end = automatic
    solved = _solve(selection)
    if solved is None:
        empty["flags"] = flags + ["Linear fits are degenerate or nearly parallel; depletion intersections are unavailable."]
        return empty
    fits, vgl, vfd = solved
    low, high = block[0][0], block[-1][0]
    if not (low < vgl < vfd <= high):
        empty.update(windows=fits)
        empty["flags"] = flags + ["Fit intersections are unordered or outside measured contiguous coverage; no Vgl/Vfd is reported."]
        return empty
    if fits[1]["slope"] <= max(fits[0]["slope"], fits[2]["slope"], 0):
        empty.update(windows=fits)
        empty["flags"] = flags + ["The middle 1/C² slope is not steeper than both outer regions."]
        return empty
    amplitude = max(p[1] for p in block) - min(p[1] for p in block)
    for fit in fits:
        fit["normalized_rmse"] = fit["rmse"] / amplitude if amplitude > 0 else None
        # R² is ill-conditioned for an almost horizontal baseline/plateau.
        # Retain R², but use the measured full-curve scale to identify a poor
        # outer fit instead of flagging harmless sub-percent plateau noise.
        if fit["r2"] < min_r2 and (fit["name"] == "bulk" or fit["normalized_rmse"] > .01):
            flags.append(f"{fit['name'].replace('_', ' ').capitalize()} fit R² {fit['r2']:.3f} is below {min_r2:g}.")
    if fits[1]["count"] < 5:
        flags.append("Sparse transition: fewer than five points constrain the middle fit.")
    sensitivity = []
    # Refit actual neighboring windows; this span is method sensitivity, not CI.
    for left, right in ((middle_start - 1, middle_end), (middle_start, middle_end + 1),
                        (middle_start + 1, middle_end), (middle_start, middle_end - 1)):
        if left < 0 or right >= len(block) or right - left + 1 < 3:
            continue
        middle = block[left:right + 1]
        if middle[0][0] <= selection[0][-1][0] or middle[-1][0] >= selection[2][0][0]:
            continue
        changed = _solve([selection[0], middle, selection[2]])
        if changed is not None and low < changed[1] < changed[2] <= high:
            sensitivity.append(changed[1])
    sensitivity = max([vgl] + sensitivity) - min([vgl] + sensitivity) if sensitivity else None
    steps = [block[i + 1][0] - block[i][0] for i in range(middle_start, middle_end)]
    spacing = statistics.median(steps) if steps else None
    if sensitivity is not None and sensitivity > max(.2, (spacing or .2) * 2):
        flags.append("Vgl changes substantially when the middle fit window is perturbed.")
    if len(blocks) > 1:
        flags.append("Only the longest contiguous valid block was fitted; other blocks remain visible as raw data.")
    return {**empty, "vgl": vgl, "vfd": vfd, "vbulk": vfd - vgl,
            "status": "provisional" if flags else "valid", "flags": flags, "windows": fits,
            "fit_window_sensitivity": sensitivity, "transition_step": spacing,
            "fitted_point_count": sum(fit["count"] for fit in fits)}


def _distribution(entries):
    available = [entry for entry in entries if entry["vgl"] is not None]
    values = [entry["vgl"] for entry in available]
    return {"values": values, "count": len(values), "valid_count": sum(e["status"] == "valid" for e in available),
            "provisional_count": sum(e["status"] == "provisional" for e in available),
            "unavailable_count": len(entries) - len(available),
            "mean": statistics.fmean(values) if values else None,
            "std": statistics.stdev(values) if len(values) > 1 else None,
            "min": min(values, default=None), "max": max(values, default=None),
            "statistics_scope": "Available candidates, including explicitly provisional fits; sample standard deviation is not a confidence interval."}


def summarize_cv(traces):
    groups = {"row": [], "column": [], "pixel": [], "single": []}
    for trace in traces:
        if trace.get("kind") != "CV":
            continue
        fit = trace["cv_fit"]
        mode = trace.get("selection_mode")
        scope = "pixel" if mode == "channel" else mode if mode in groups else "single"
        entry = {key: trace.get(key) for key in ("label", "target", "row", "column", "selection_mode", "simulation", "filename")}
        entry.update(trace_id=trace["id"], axis_index=trace.get("row") if scope == "row" else trace.get("column") if scope == "column" else trace.get("target"),
                     **{key: fit.get(key) for key in ("vgl", "vfd", "vbulk", "status", "flags", "fit_window_sensitivity")})
        groups[scope].append(entry)
    projection = {"method": "additive_row_column_estimate", "measured": False,
                  "quantity": "row_column_vgl_contrast", "warning": PROJECTION_WARNING,
                  "values": [], "row_count": 0, "column_count": 0}
    # Duplicate aggregate targets are ambiguous; do not silently average repeats.
    indexed = {}
    for scope in ("row", "column"):
        indices = {}
        for entry in groups[scope]:
            if entry["axis_index"] is not None:
                indices.setdefault(entry["axis_index"], []).append(entry)
        indexed[scope] = {i: entries[0] for i, entries in indices.items()
                          if len(entries) == 1 and entries[0]["vgl"] is not None}
    rows, columns = indexed["row"], indexed["column"]
    projection.update(row_count=len(rows), column_count=len(columns))
    provenances = {entry.get("simulation") for entry in list(rows.values()) + list(columns.values())}
    compatible = len(provenances) <= 1
    projection["simulation"] = next(iter(provenances)) if len(provenances) == 1 else None
    if not compatible:
        projection["warning"] += " Projection is unavailable because hardware, simulation or unknown acquisition origins are mixed."
    if rows and columns and compatible:
        row_mean = statistics.fmean(entry["vgl"] for entry in rows.values())
        column_mean = statistics.fmean(entry["vgl"] for entry in columns.values())
        center = (row_mean + column_mean) / 2
        projection.update(center=center, row_mean=row_mean, column_mean=column_mean,
                          formula="(row Vgl - mean row Vgl) + (column Vgl - mean column Vgl) + (mean row Vgl + mean column Vgl)/2")
        for row, row_entry in rows.items():
            for column, column_entry in columns.items():
                projection["values"].append({"row": row, "column": column,
                    "value": row_entry["vgl"] - row_mean + column_entry["vgl"] - column_mean + center,
                    "row_vgl": row_entry["vgl"], "column_vgl": column_entry["vgl"],
                    "status": "provisional" if "provisional" in (row_entry["status"], column_entry["status"]) else "valid",
                    "simulation": row_entry.get("simulation"), "measured": False})
    grouped = bool(groups["row"] or groups["column"])
    warnings = [projection["warning"]] if grouped else []
    return {"method": METHOD, "quantity_scope": "aggregate_group_candidates" if grouped else "individual_pad_candidates",
            "rows": groups["row"], "columns": groups["column"], "pixels": groups["pixel"], "single": groups["single"],
            "distributions": {scope: _distribution(entries) for scope, entries in groups.items()},
            "projection": projection, "warnings": warnings,
            "units": {"voltage": "V", "inverse_c2": "pF^-2"},
            "individual_pad_acquired_target_count": len({e["target"] for e in groups["pixel"] if e["target"] is not None}),
            "individual_pad_fit_count": len({e["target"] for e in groups["pixel"] if e["target"] is not None and e["vgl"] is not None}),
            "qc_individual_pad_count": len({e["target"] for e in groups["pixel"] if e["target"] is not None and e["status"] == "valid" and e.get("simulation") is False}),
            "qc_coverage_note": "Counts distinguish acquired targets, available candidates and numerically valid hardware fits. They do not certify calibration, spatial sampling or QC acceptance.",
            "qc_minimum_individual_pads_256": 26}
