"""Row/column group screening; deliberately does not reconstruct pad currents."""
import math
import statistics


def _finite(value):
    try:
        return None if isinstance(value, bool) else float(value) if math.isfinite(float(value)) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _cv_summary(points, config, run_id):
    """Use the same offline three-line fit as Results Analysis, per first leg.

    The saved ``voltage`` column is the commanded bias. Missing values remain
    explicit gaps; later return or repeated sweeps cannot repair an incomplete
    first outward sweep. No instrument or acquisition adapters are imported.
    """
    from .analysis import _bool, _branches
    from .cv_analysis import fit_depletion, summarize_cv

    curves = {}
    default_simulation = True if config.get("mode") == "simulation" else False if config.get("mode") == "hardware" else None
    for point in points:
        mode, target = point["selection_mode"], int(float(point["target"]))
        # Distinct origins remain distinct observations rather than being
        # silently averaged or reconstructed as one measured curve.
        simulation = _bool(point["simulation"]) if "simulation" in point else default_simulation
        key = (mode, target, simulation)
        curves.setdefault(key, []).append({
            "voltage_command": _finite(point.get("voltage")),
            "voltage": _finite(point.get("voltage")),
            "capacitance": _finite(point.get("capacitance")),
            "resistance": _finite(point.get("resistance")),
        })
    traces = []
    for (mode, target, simulation), curve in curves.items():
        _branches(curve)
        first_leg = [point for point in curve if point["sweep_leg"] == 0]
        fit = fit_depletion(first_leg)
        fit.update(calibration_status=config.get("cv_calibration_status", "unverified"),
                   quantity_scope="aggregate_group_candidate", voltage_source="command")
        traces.append({"id": f"{run_id}:{mode}:{target}:{simulation}", "kind": "CV",
                       "label": f"Row {chr(65 + target)}" if mode == "row" else f"Column {target:02d}",
                       "target": target, "selection_mode": mode,
                       "row": target if mode == "row" else None,
                       "column": target if mode == "column" else None,
                       "simulation": simulation, "filename": "points.csv", "cv_fit": fit,
                       "point_count": len(first_leg), "acquired_point_count": len(curve)})
    result = summarize_cv(traces)
    by_id = {trace["id"]: trace for trace in traces}
    for scope in ("rows", "columns"):
        for entry in result[scope]:
            trace = by_id[entry["trace_id"]]
            entry.update(point_count=trace["point_count"], acquired_point_count=trace["acquired_point_count"])
    result.update(sweep_branch="first_outward", voltage_source="command",
                  calibration_status=config.get("cv_calibration_status", "unverified"),
                  observed_group_count=len(traces))
    return result


def summarize_screening(points, config, run_id="", voltage=None):
    """Use the first observation at one common commanded bias, without filling gaps.

    Ratios compare each group's magnitude with its axis median. The intersection
    score is their arithmetic mean, a screening heuristic with no pad-current
    units or uniqueness claim. Return points never replace the outward reading.
    """
    kind = config.get("kind", "IV")
    allowed = ("screening", "row", "column") if kind == "CV" else ("screening",)
    if config.get("selection_mode") not in allowed:
        raise ValueError("Select a combined row/column screening result or a C–V row/column result.")
    channel = config.get("screening_current_channel", "unassigned")
    if kind == "IV" and channel not in ("pau", "smu"):
        raise ValueError("Assign the current channel connected to the selected COM group.")
    field = "capacitance" if kind == "CV" else "current_" + channel
    points = [p for p in points if p.get("selection_mode") in ("row", "column")
              and _finite(p.get("target")) in range(16)]
    requested = _finite(config.get("end_voltage", 0) if voltage is None else voltage)
    if requested is None:
        raise ValueError("Screening bias must be a finite number.")
    available = {_finite(p.get("voltage")) for p in points if p.get("selection_mode") in ("row", "column")}
    available.discard(None)
    chosen = min(available, key=lambda v: (abs(v - requested), abs(v))) if available else None
    warnings = [
        "Group measurements are not individual PAD measurements and do not replace the QC individual-pad sample.",
        "The dimensionless suspect score is a heuristic. Multiple defect locations can produce identical row/column projections.",
        "The rank-31 identifiability count describes an ideal additive projection model, not a calibrated physical model of the C-V network.",
        "The common bias is the commanded voltage. Check terminal-voltage tracking where available; a command does not prove equal physical bias across groups.",
    ]
    if chosen is not None and abs(chosen - requested) > 1e-7:
        warnings.append(f"Requested bias {requested:g} V is unavailable; all groups use {chosen:g} V. No interpolation is applied.")
    if kind == "IV":
        warnings.append(f"Selected COM current channel: {channel.upper()}. Software cannot verify the physical wiring or guard-ring ground.")
    else:
        warnings.append("Group capacitance depends on AC guard/REF and parasitics; it is not an isolated-pad capacitance sum or PAD Vgl map.")
    groups = {}
    observations = {}
    for point in points:
        bias = _finite(point.get("voltage"))
        if chosen is not None and bias is not None and abs(bias - chosen) <= 1e-7:
            observations.setdefault((point["selection_mode"], int(float(point["target"]))), []).append(point)
    for mode in ("row", "column"):
        axis = []
        for target in range(16):
            matching = observations.get((mode, target), [])
            # Preserve a missing/invalid first observation rather than substituting
            # a later return sweep or a different current channel.
            value = _finite(matching[0].get(field)) if matching else None
            axis.append({"target": target, "label": chr(65 + target) if mode == "row" else f"{target:02d}",
                         "voltage": chosen if matching else None, "value": value,
                         "magnitude": abs(value) if value is not None else None,
                         "relative_to_median": None, "point_count": len(matching)})
        magnitudes = [g["magnitude"] for g in axis if g["magnitude"] is not None]
        median = statistics.median(magnitudes) if magnitudes else 0
        if median > 0:
            for group in axis:
                if group["magnitude"] is not None:
                    group["relative_to_median"] = _finite(group["magnitude"] / median)
        else:
            warnings.append(f"No positive {mode} median is available; suspect scores remain unavailable.")
        groups[mode] = axis
    if any(g["value"] is None for axis in groups.values() for g in axis):
        warnings.append("Some groups have no valid observation at this bias; missing values and their intersections remain unmeasured.")
    scores = [[None if row["relative_to_median"] is None or col["relative_to_median"] is None
               else .5 * row["relative_to_median"] + .5 * col["relative_to_median"]
               for col in groups["column"]] for row in groups["row"]]
    result = {"run_id": run_id, "kind": kind, "simulation": config.get("mode") == "simulation",
            "current_channel": channel if kind == "IV" else None,
            "requested_voltage": requested, "voltage": chosen,
            "rows": groups["row"], "columns": groups["column"], "suspect_scores": scores,
            "unit": "A" if kind == "IV" else "F",
            "metric": "Selected-group current" if kind == "IV" else "Group capacitance",
            "warnings": warnings, "individual_pad_measurements": 0,
            "identifiability": {"independent_projections": 31, "unknown_pads": 256, "free_dimensions": 225}}
    if kind == "CV":
        result["cv_analysis"] = _cv_summary(points, config, run_id)
        for mode, key in (("row", "rows"), ("column", "columns")):
            counts = {entry["target"]: entry["point_count"] for entry in result["cv_analysis"][key]}
            for group in result[key]:
                group["point_count"] = counts.get(group["target"], 0)
    return result
