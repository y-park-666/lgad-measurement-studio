"""Offline, read-only analysis of registered LGAD result folders.

No measurement adapters are imported here. Values remain in SI units and missing
measurements remain missing. The Torino notebook is a methodology reference, not
a source of device-specific acceptance limits for these measurements.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import statistics
import threading
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from .cv_analysis import fit_depletion, summarize_cv, validate_windows


REFERENCE = {
    "url": "https://github.com/icosivi/Torino_ETL_QAQC/tree/PRE-SERIE_FBK_ETL-site_16x16",
    "branch": "PRE-SERIE_FBK_ETL-site_16x16",
    "commit": "98653e1cbb8a5daa170a6745c03bf7fa3291c733",
    "notebook": "ETL-site_IV.ipynb",
    "cv_url": "https://github.com/icosivi/Torino_ETL_QAQC/tree/PRE-SERIE_FBK_ETL-site_QC-TS",
    "cv_branch": "PRE-SERIE_FBK_ETL-site_QC-TS",
    "cv_commit": "30b52a1e68418dbdde9a5c27a3ef791f86f026af",
    "cv_notebook": "Vgl_uniformity_ETL-site_CV.ipynb",
}
MAX_FILES = 512
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_IMPORT_BYTES = 32 * 1024 * 1024
MAX_POINTS = 500_000
_NUMERIC_FIELDS = ("voltage_command", "voltage_measured", "voltage_source", "current_smu", "current_pau", "capacitance", "resistance")
_DERIVED_PREFIXES = ("analysis", "qc_", "plot", ".", "__")


def _finite(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _median(values):
    values = [v for v in values if v is not None and math.isfinite(v)]
    return statistics.median(values) if values else None


def _uid(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:24]


def _mode(value):
    value = str(value or "").strip().lower()
    return {"pixel": "channel", "col": "column", "individual channels": "channel"}.get(value, value if value in ("channel", "row", "column", "single") else "single")


def _target_info(mode, target, fallback):
    number = _finite(target)
    target = int(number) if number is not None and number.is_integer() else None
    if mode == "channel" and target is not None and 0 <= target < 256:
        row, column = divmod(target, 16)
        return {"target": target, "row": row, "column": column, "label": f"{chr(65 + row)}{column:02d}", "selection_mode": mode}
    if mode == "row" and target is not None and 0 <= target < 16:
        return {"target": target, "row": target, "column": None, "label": f"Row {chr(65 + target)}", "selection_mode": mode}
    if mode == "column" and target is not None and 0 <= target < 16:
        return {"target": target, "row": None, "column": target, "label": f"Column {target:02d}", "selection_mode": mode}
    return {"target": None, "row": None, "column": None, "label": fallback, "selection_mode": "single"}


def _filename_target(path):
    stem = path.stem
    match = re.search(r"_([A-P])(\d{2})$", stem, re.I)
    if match and int(match.group(2)) < 16:
        return _target_info("channel", (ord(match.group(1).upper()) - 65) * 16 + int(match.group(2)), stem)
    match = re.search(r"_([A-P])$", stem, re.I)
    if match and ("ROW" in stem.upper() or "ROW" in path.parent.name.upper()):
        return _target_info("row", ord(match.group(1).upper()) - 65, stem)
    match = re.search(r"_(\d{2})$", stem)
    if match and ("COL" in stem.upper() or "COL" in path.parent.name.upper()):
        return _target_info("column", int(match.group(1)), stem)
    return _target_info("single", None, stem)


def _column(token):
    """Return canonical name and scale, without guessing multi-pad currents."""
    token = token.strip().lstrip("#").strip().replace("μ", "u").replace("µ", "u")
    name = re.sub(r"[\[\(].*?[\]\)]", "", token).strip().lower()
    name = re.sub(r"[^a-z0-9]", "", name)
    aliases = {
        "vinput": "voltage_command", "vinputv": "voltage_command", "voltage": "voltage_command",
        "voltagecommand": "voltage_command", "vcommand": "voltage_command", "sourcev": "voltage_command",
        "v": "voltage_command", "bias": "voltage_command", "biasvoltage": "voltage_command",
        "vpau": "voltage_command", "vsmu": "voltage_measured", "voltagemeasured": "voltage_measured",
        "ismu": "current_smu", "currentsmu": "current_smu", "current": "current_smu", "i": "current_smu",
        "ipau": "current_pau", "currentpau": "current_pau", "c": "capacitance", "capacitance": "capacitance",
        "r": "resistance", "resistance": "resistance", "target": "target", "kind": "kind",
        "simulation": "simulation", "selectionmode": "selection_mode", "time": "time",
        "voltagesource": "voltage_source", "vsource": "voltage_source", "samples": "samples",
        "padname": "pad_name", "campaign": "campaign", "measurementsystem": "measurement_system",
        "segment": "segment", "step": "step", "settletime": "settle_time", "maxrate": "max_rate",
        "voltagecommandedat": "voltage_commanded_at", "readstartedat": "read_started_at",
        "readcompletedat": "read_completed_at", "elapsedsincecommand": "elapsed_since_command",
        "screeningtarget": "screening_target", "profile": "profile", "lcrspeed": "lcr_speed",
        "calibrationstatus": "calibration_status", "capacitancestd": "capacitance_std",
        "resistancestd": "resistance_std", "elapsedtime": "elapsed_time", "sampleindex": "sample_index",
        "blockindex": "block_index",
    }
    canonical = aliases.get(name)
    unit_match = re.search(r"[\[\(]\s*([^\]\)]+)", token)
    unit = unit_match.group(1).strip() if unit_match else ""
    scales = {"mA": 1e-3, "uA": 1e-6, "nA": 1e-9, "pA": 1e-12,
              "mV": 1e-3, "pF": 1e-12, "nF": 1e-9, "uF": 1e-6, "kOhm": 1e3, "MOhm": 1e6}
    return canonical, scales.get(unit, 1.0)


def _bool(value):
    if isinstance(value, bool):
        return value
    value = str(value).strip().lower()
    return True if value in ("true", "1", "yes", "simulation") else False if value in ("false", "0", "no", "hardware") else None


def _interpolate(points, field, voltage):
    """First consecutive bracket in acquisition order; no gaps/extrapolation."""
    for index, point in enumerate(points):
        x, y = point.get("voltage"), point.get(field)
        if x is not None and y is not None and math.isclose(x, voltage, rel_tol=0, abs_tol=1e-9):
            return abs(y) if field.startswith("current") else y
        if index + 1 >= len(points):
            continue
        right = points[index + 1]
        x0, x1, y0, y1 = x, right.get("voltage"), y, right.get(field)
        if None in (x0, x1, y0, y1) or x0 == x1:
            continue
        if min(x0, x1) <= voltage <= max(x0, x1):
            # Magnitudes are interpolated for current-magnitude statistics.
            if field.startswith("current"):
                y0, y1 = abs(y0), abs(y1)
            return y0 + (y1 - y0) * (voltage - x0) / (x1 - x0)
    return None


def _crossing(points, field, threshold):
    usable = [(n, p) for n, p in enumerate(points) if p.get("voltage") is not None and p.get(field) is not None]
    if not usable:
        return None, "unavailable"
    for start in range(len(points) - 2):
        window = points[start:start + 3]
        if not all(p.get("voltage") is not None and p.get(field) is not None and abs(p[field]) >= threshold for p in window):
            continue
        if start == usable[0][0]:
            return None, "left_censored"
        previous, point = points[start - 1], points[start]
        if previous.get("voltage") is None or previous.get(field) is None:
            # A missing preceding sample gives an interval, not a measured onset.
            return None, "left_censored"
        y0, y1 = abs(previous[field]), abs(point[field])
        if y0 >= threshold or y1 == y0:
            return None, "left_censored"
        return previous["voltage"] + (point["voltage"] - previous["voltage"]) * (threshold - y0) / (y1 - y0), "crossed"
    return None, "not_reached"


def _branches(points):
    """Segment by requested sweep direction, retaining measured foldback."""
    direction = None
    leg = 0
    previous = None
    for point in points:
        x = point.get("voltage_command")
        if x is None:
            x = point.get("voltage_measured")
        if x is not None and previous is not None:
            delta = x - previous
            if abs(delta) > 1e-8:
                sign = 1 if delta > 0 else -1
                if direction is None:
                    direction = sign
                elif sign != direction:
                    leg += 1
                    direction = sign
        point["branch"] = "return" if leg % 2 else "outward"
        point["sweep_leg"] = leg
        if x is not None:
            previous = x


class AnalysisService:
    """Discover trusted files and perform offline analysis without instruments."""

    def __init__(self, data_dir: Path, legacy_root: Path | None = None):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.legacy_root = Path(legacy_root).expanduser().resolve() if legacy_root is not None else (Path.home() / "LGAD_measurement/result").resolve()
        self.import_root = self.data_dir.parent / "analysis_imports"
        self._lock = threading.RLock()
        self._registry = {}
        self._cache = OrderedDict()

    @staticmethod
    def summary_csv(result):
        return summary_csv(result)

    def _roots(self):
        return [("legacy", "Desktop measurement results", self.legacy_root), ("browser", "Browser acquisitions", self.data_dir), ("import", "Uploaded analysis data", self.import_root)]

    @staticmethod
    def _safe(path, root):
        try:
            relative = path.relative_to(root)
            current = root
            for part in relative.parts:
                current = current / part
                if current.is_symlink():
                    return False
            return path.resolve().is_relative_to(root)
        except (ValueError, OSError, RuntimeError):
            return False

    def _files(self, directory, root):
        return sorted((p for p in directory.iterdir() if p.is_file() and self._safe(p, root) and p.suffix.lower() in (".txt", ".csv") and not p.name.lower().startswith(_DERIVED_PREFIXES)), key=lambda p: p.name)[:MAX_FILES]

    def _metadata(self, directory, root):
        for name in ("meta.json", "import.json"):
            path = directory / name
            if path.is_file() and self._safe(path, root):
                try:
                    if path.stat().st_size > 256_000:
                        continue
                    value = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(value, dict):
                        return value
                except (OSError, ValueError, UnicodeError):
                    pass
        return {}

    def _session(self, directory, root, source, files):
        metadata = self._metadata(directory, root)
        config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
        name = directory.name.upper()
        kind = str(metadata.get("kind") or config.get("kind") or ("CV" if name.startswith("CV_") else "IV")).upper()
        mode = metadata.get("selection_mode") or config.get("selection_mode")
        if not mode:
            modes = {_filename_target(p)["selection_mode"] for p in files}
            mode = next(iter(modes)) if len(modes) == 1 else "mixed"
        simulation = _bool(metadata.get("simulation"))
        if simulation is None:
            simulation = _bool(metadata.get("mode") or config.get("mode"))
        date = metadata.get("created_at")
        if not isinstance(date, str):
            match = re.search(r"(\d{4}-\d{2}-\d{2})T(\d{2})(\d{2})(\d{2})", directory.name)
            date = f"{match[1]}T{match[2]}:{match[3]}:{match[4]}" if match else datetime.fromtimestamp(directory.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        relative = directory.relative_to(root).as_posix()
        return {
            "id": _uid(source + ":" + str(root) + ":" + relative),
            "sensor_name": str(metadata.get("sensor_name") or config.get("sensor_name") or (directory.parent.name if source == "legacy" else directory.name)),
            "date": date, "kind": kind if kind in ("IV", "CV") else "IV", "selection_mode": mode,
            "source": source, "relative_path": relative, "file_count": len(files),
            "status": str(metadata.get("status") or ("partial" if "ABORTED" in name else "recorded")),
            "simulation": simulation,
            "measurement_system": metadata.get("measurement_system") or config.get("measurement_system", "matrix"),
            "pad_name": str(metadata.get("pad_name") or config.get("pad_name") or ""),
            "campaign": str(metadata.get("campaign") or config.get("campaign") or ""),
            "cv_acquisition": metadata.get("cv_acquisition") or config.get("cv_acquisition", "sweep"),
            "frequency": config.get("frequency"), "ac_level": config.get("ac_level"),
            "lcr_model": config.get("lcr_model"), "lcr_speed": config.get("lcr_speed"),
            "cv_calibration_status": metadata.get("cv_calibration_status") or config.get("cv_calibration_status", "unknown"),
            "screening_current_channel": config.get("screening_current_channel", "unassigned"),
        }

    def list_sessions(self):
        with self._lock:
            registry, warnings = {}, []
            stability_sessions = 0
            for source, _label, root in self._roots():
                if not root.is_dir():
                    continue
                visited = 0
                try:
                    for current, dirs, _names in os.walk(root, followlinks=False):
                        directory = Path(current)
                        depth = len(directory.relative_to(root).parts)
                        dirs[:] = sorted(d for d in dirs if not d.lower().startswith(_DERIVED_PREFIXES) and self._safe(directory / d, root))
                        if depth >= (3 if source == "legacy" else 1):
                            dirs[:] = []
                        visited += 1
                        if visited > 4000:
                            warnings.append(f"{source}: folder discovery stopped at the 4,000-folder limit.")
                            break
                        candidate = depth > 0 and (bool(re.match(r"^(IV|CV)_", directory.name, re.I)) if source == "legacy" else depth == 1)
                        if not candidate or not self._safe(directory, root):
                            continue
                        files = self._files(directory, root)
                        if source == "browser":
                            files = [p for p in files if p.name == "points.csv"]
                        if not files:
                            continue
                        session = self._session(directory, root, source, files)
                        if session.get("cv_acquisition") == "stability" or directory.name.upper().startswith("CV_STABILITY"):
                            # These repeated fixed-bias time traces are not C(V) sweeps.
                            stability_sessions += 1
                            dirs[:] = []
                            continue
                        registry[session["id"]] = {"session": session, "path": directory, "root": root, "files": files}
                        dirs[:] = []
                except (OSError, ValueError) as exc:
                    warnings.append(f"{source}: could not inspect some result folders ({type(exc).__name__}).")
            self._registry = registry
            if stability_sessions:
                warnings.append(f"{stability_sessions} fixed-bias stability session(s) excluded from voltage-sweep analysis. Use the measurement workspace time plots and raw readings CSV.")
            sessions = sorted((record["session"] for record in registry.values()), key=lambda s: s["date"], reverse=True)
            sessions.sort(key=lambda s: s["simulation"] is True)
            return {"sessions": sessions, "roots": [{"id": source, "label": label, "path": str(root)} for source, label, root in self._roots()], "reference": dict(REFERENCE), "warnings": warnings}

    def _record(self, session_id):
        if not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{24}", session_id):
            raise ValueError("Select a registered analysis session.")
        self.list_sessions()
        record = self._registry.get(session_id)
        if record is None:
            raise ValueError("The analysis session was not found. Refresh the session list.")
        if not self._safe(record["path"], record["root"]):
            raise ValueError("The result folder is outside the registered analysis roots.")
        return record

    def _parse_file(self, path, session):
        warnings = []
        if path.stat().st_size > 8 * 1024 * 1024:
            return [], [f"{path.name}: skipped a file larger than the 8 MiB local-read limit."], {"skipped_rows": 0, "missing_values": 0}
        try:
            content = path.read_text(encoding="utf-8-sig")
        except (UnicodeError, OSError):
            return [], [f"{path.name}: could not read a UTF-8 text file."], {"skipped_rows": 0, "missing_values": 0}
        lines = content.splitlines()
        header = None
        delimiter = None
        data_start = 0
        assumed_header = False
        for index, line in enumerate(lines):
            clean = line.strip().lstrip("#").strip()
            if not clean:
                continue
            # NumPy text exports use tab-separated headers but space-separated
            # data. Treat every non-CSV separator as ordinary whitespace.
            delimiter = "," if "," in clean else None
            tokens = next(csv.reader([clean], delimiter=delimiter)) if delimiter else clean.split()
            candidate = [_column(t) for t in tokens]
            if any(c[0] in ("voltage_command", "voltage_measured") for c in candidate):
                header, data_start = candidate, index + 1
                unknown = [tokens[i] for i, column in enumerate(candidate) if column[0] is None]
                if unknown:
                    warnings.append(f"{path.name}: unsupported columns were ignored: {', '.join(unknown[:8])}.")
                break
            if line.lstrip().startswith("#"):
                continue
            if len(tokens) == 2 and all(_finite(t) is not None for t in tokens):
                header, data_start = [("voltage_command", 1.0), ("current_smu", 1.0)], index
                assumed_header = True
                warnings.append(f"{path.name}: headerless two-column voltage/current data; SI units assumed.")
                break
            return [], [f"{path.name}: no supported voltage/current or capacitance header; file skipped."], {"skipped_rows": 0, "missing_values": 0}
        if not header:
            return [], [f"{path.name}: file is empty or has no supported header."], {"skipped_rows": 0, "missing_values": 0}
        fields = {key for key, _ in header if key}
        if not fields.intersection(("current_smu", "current_pau", "capacitance", "resistance")):
            return [], warnings + [f"{path.name}: no supported measurement columns; multi-pad currents require explicit column selection and were not merged."], {"skipped_rows": 0, "missing_values": 0}
        groups = OrderedDict()
        skipped, missing = 0, 0
        inferred = _filename_target(path)
        is_browser = "selection_mode" in fields and "target" in fields
        is_knu = "voltage_measured" in fields or "current_pau" in fields or path.name == "points.csv"
        previous_group = None
        for index, line in enumerate(lines[data_start:], data_start + 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            tokens = next(csv.reader([line], delimiter=delimiter)) if delimiter else line.split()
            if len(tokens) != len(header):
                skipped += 1
                if previous_group is not None:
                    groups[previous_group]["points"].append({key: None for key in _NUMERIC_FIELDS})
                continue
            explicit_kind = next((token.strip() for token, (field, _scale) in zip(tokens, header) if field == "kind"), "")
            row_kind = str(explicit_kind or ("CV" if "capacitance" in fields else session["kind"])).upper()
            values = {}
            for token, (field, scale) in zip(tokens, header):
                if field in _NUMERIC_FIELDS:
                    number = _finite(token)
                    values[field] = _finite(number * scale) if number is not None else None
                    # Browser C–V exports deliberately leave these I–V-only
                    # channels blank. They remain None, but are not malformed
                    # readings. Explicit NaN/Inf/invalid tokens still count.
                    optional_cv_blank = row_kind == "CV" and field in ("current_smu", "voltage_measured") and not token.strip()
                    if values[field] is None and not optional_cv_blank:
                        missing += 1
                elif field:
                    values[field] = token.strip()
            kind = str(values.get("kind") or ("CV" if "capacitance" in fields else session["kind"])).upper()
            kind = "CV" if kind == "CV" else "IV"
            simulation = _bool(values.get("simulation")) if "simulation" in values else session["simulation"]
            info = _target_info(_mode(values.get("selection_mode")), values.get("target"), path.stem) if is_browser else inferred
            if info["selection_mode"] == "single" and session.get("pad_name"):
                info["label"] = f"Pad {session['pad_name']}"
            key = (kind, info["selection_mode"], info["target"], simulation)
            if key not in groups:
                groups[key] = {**info, "id": _uid(session["id"] + ":" + path.name + ":" + str(key)), "kind": kind,
                               "simulation": simulation, "filename": path.name, "points": [], "warnings": [],
                               "_knu_polarity": is_knu, "_assumed_header": assumed_header}
            point = {field: values.get(field) for field in _NUMERIC_FIELDS}
            groups[key]["points"].append(point)
            previous_group = key
            if sum(len(g["points"]) for g in groups.values()) >= MAX_POINTS:
                warnings.append(f"{path.name}: parsing stopped at the {MAX_POINTS:,}-point limit.")
                break
        if skipped:
            warnings.append(f"{path.name}: skipped {skipped} malformed data row(s); gaps were retained to avoid interpolation across them.")
        if missing:
            warnings.append(f"{path.name}: {missing} missing or non-finite numeric value(s) were retained as missing.")
        if not groups:
            warnings.append(f"{path.name}: no measurement rows.")
        for trace in groups.values():
            trace["warnings"].extend(warnings)
            _branches(trace["points"])
        return list(groups.values()), warnings, {"skipped_rows": skipped, "missing_values": missing}

    def _load(self, record):
        signatures = tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in record["files"] if self._safe(p, record["root"]))
        session = record["session"]
        key = (session["id"], session["kind"], session["simulation"], session["selection_mode"], session.get("pad_name"), signatures)
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        traces, warnings = [], []
        counts = {"skipped_rows": 0, "missing_values": 0}
        for path in record["files"]:
            if not self._safe(path, record["root"]):
                warnings.append(f"{path.name}: a symbolic link or unregistered path was skipped.")
                continue
            parsed, messages, stats = self._parse_file(path, record["session"])
            traces.extend(parsed)
            warnings.extend(messages)
            for name in counts:
                counts[name] += stats[name]
            if sum(len(trace["points"]) for trace in traces) >= MAX_POINTS:
                warnings.append(f"Session parsing stopped at the {MAX_POINTS:,}-point limit.")
                break
        seen = set()
        for trace in traces:
            if trace["label"] in seen:
                trace["label"] += " [" + trace["filename"] + "]"
                warnings.append("Duplicate target labels were retained as separate traces; map entries are not averaged.")
            seen.add(trace["label"])
        result = traces, list(dict.fromkeys(warnings)), counts
        self._cache[key] = result
        while len(self._cache) > 3:
            self._cache.popitem(last=False)
        return result

    @staticmethod
    def _settings(payload):
        if not isinstance(payload, dict):
            raise ValueError("Analysis settings must be an object.")
        settings = {"current_channel": payload.get("current_channel", "smu"), "voltage_axis": payload.get("voltage_axis", "measured"), "sweep_branch": payload.get("sweep_branch", "outward")}
        settings["analysis_kind"] = payload.get("analysis_kind", "all")
        if settings["analysis_kind"] not in ("all", "IV", "CV"):
            raise ValueError("Select I–V or C–V analysis.")
        settings["cv_fit_windows"] = validate_windows(payload.get("cv_fit_windows"))
        min_r2 = _finite(payload.get("cv_min_r2", .95))
        if isinstance(payload.get("cv_min_r2"), bool) or min_r2 is None or not 0 <= min_r2 <= 1:
            raise ValueError("C–V minimum fit R² must be between 0 and 1.")
        settings["cv_min_r2"] = min_r2
        for name, options in (("current_channel", ("smu", "pau")), ("voltage_axis", ("measured", "command")), ("sweep_branch", ("outward", "return", "all"))):
            if settings[name] not in options:
                raise ValueError(f"Select a valid {name.replace('_', ' ')}.")
        for name, default, low, high in (("reference_voltage", 200, 0, 10000), ("threshold_current", 1e-6, 1e-15, 1), ("k_threshold", 20, 0.01, 10000), ("k_min_voltage", 100, 0, 10000)):
            value = _finite(payload.get(name, default))
            if isinstance(payload.get(name), bool) or value is None or not low <= value <= high:
                raise ValueError(f"Enter a finite {name.replace('_', ' ')} between {low:g} and {high:g}.")
            settings[name] = value
        selected = payload.get("selected_targets", [])
        if not isinstance(selected, list) or len(selected) > 1024 or any(not isinstance(s, (str, int)) or isinstance(s, bool) for s in selected):
            raise ValueError("Selected targets must be an array of target labels.")
        settings["selected_targets"] = selected
        return settings

    def _analyze_record(self, record, settings):
        raw_traces, warnings, counts = self._load(record)
        traces = []
        current_field = "current_" + settings["current_channel"]
        for raw in raw_traces:
            if settings["analysis_kind"] != "all" and raw["kind"] != settings["analysis_kind"]:
                continue
            messages = list(raw["warnings"])
            readback = any(p["voltage_measured"] is not None for p in raw["points"])
            use_measured = settings["voltage_axis"] == "measured" and readback
            if settings["voltage_axis"] == "measured" and not readback:
                messages.append("Measured voltage readback is absent; the plot uses recorded requested/bias voltage.")
            raw_voltages = [p.get("voltage_command") for p in raw["points"] if p.get("voltage_command") is not None]
            polarity = -1
            if not raw["_knu_polarity"] and raw_voltages and min(raw_voltages) >= 0:
                polarity = 1
                messages.append("Non-negative imported voltages are displayed as positive recorded bias; polarity is not inferred from current.")
            points = []
            for original in raw["points"]:
                point = dict(original)
                axis = point["voltage_measured"] if use_measured else point["voltage_command"]
                point["voltage"] = polarity * axis if axis is not None else None
                point["k_factor"] = None
                capacitance = point.get("capacitance")
                point["inverse_c2"] = (1 / (capacitance * 1e12)) ** 2 if capacitance is not None and capacitance > 1e-24 else None
                points.append(point)
            branch = settings["sweep_branch"]
            selected_points = [p for p in points if branch == "all" or p["branch"] == branch]
            # Metrics never bridge sweep legs, even when all legs are plotted.
            metric_leg = 1 if branch == "return" else 0
            metric_points = [p for p in points if p["sweep_leg"] == metric_leg]
            if branch == "return":
                outward = [p for p in points if p["sweep_leg"] == 0]
                if metric_points and outward:
                    metric_points = [outward[-1]] + metric_points
            if max((p["sweep_leg"] for p in points), default=0) > 1:
                messages.append("More than two sweep legs are recorded. Metrics use the first selected outward/return leg; later legs are retained with plot gaps.")
            errors = [abs(p["voltage_command"] - p["voltage_measured"]) for p in metric_points if p["voltage_command"] is not None and p["voltage_measured"] is not None]
            tracking_error = max(errors, default=None)
            limiting = False
            for index in range(len(metric_points) - 2) if raw["kind"] == "IV" else []:
                window = metric_points[index:index + 3]
                currents = [abs(p["current_smu"]) if p.get("current_smu") is not None else None for p in window]
                tracking = any(p.get("voltage_command") is not None and p.get("voltage_measured") is not None and abs(p["voltage_command"]) >= 10 and abs(p["voltage_command"] - p["voltage_measured"]) > max(1, abs(p["voltage_command"]) * .05) for p in window)
                if all(i is not None and .00090 <= i <= .00110 for i in currents) and max(currents) - min(currents) <= .00005 and tracking:
                    limiting = True
                    break
            if limiting:
                messages.append("A near-1 mA SMU plateau with voltage-tracking loss suggests current limiting; no compliance status bit is recorded.")
            current_at_reference = _interpolate(metric_points, current_field, settings["reference_voltage"]) if raw["kind"] == "IV" else None
            capacitance_at_reference = _interpolate(metric_points, "capacitance", settings["reference_voltage"]) if raw["kind"] == "CV" else None
            threshold_voltage, threshold_status = _crossing(metric_points, current_field, settings["threshold_current"]) if raw["kind"] == "IV" else (None, "not_applicable")
            k_voltage = None
            nonmonotonic_k_count = 0
            for leg in sorted({p["sweep_leg"] for p in points}) if raw["kind"] == "IV" else []:
                leg_points = [p for p in points if p["sweep_leg"] == leg]
                for index in range(1, len(leg_points) - 1):
                    left, point, right = leg_points[index - 1:index + 2]
                    x0, x, x1 = left["voltage"], point["voltage"], right["voltage"]
                    i0, current, i1 = left.get(current_field), point.get(current_field), right.get(current_field)
                    if None in (x0, x, x1, i0, current, i1) or abs(current) < 1e-15:
                        continue
                    if (x - x0) * (x1 - x) <= 0:
                        nonmonotonic_k_count += 1
                        continue
                    # K is a current-magnitude diagnostic. A sign-changing raw
                    # noise floor must not manufacture a logarithmic derivative.
                    if i0 * current <= 0 or current * i1 <= 0:
                        continue
                    i0, current, i1 = abs(i0), abs(current), abs(i1)
                    k_left = (current - i0) / (x - x0) * x / current
                    k_right = (i1 - current) / (x1 - x) * x / current
                    point["k_factor"] = k_right if math.isfinite(k_right) else None
                    if (not limiting and k_voltage is None and leg == metric_leg and index >= 5 and x >= settings["k_min_voltage"] and k_left < settings["k_threshold"] <= k_right):
                        k_voltage = x
            if nonmonotonic_k_count:
                messages.append(f"K diagnostics skipped {nonmonotonic_k_count} repeated or non-monotonic voltage neighborhood(s); voltage foldback is not a physical breakdown measurement.")
            currents = [abs(p[current_field]) for p in metric_points if p.get(current_field) is not None]
            valid_points = sum(p["voltage"] is not None and any(p.get(f) is not None for f in ("current_smu", "current_pau", "capacitance", "resistance")) for p in selected_points)
            metrics = {"current_at_reference": current_at_reference, "capacitance_at_reference": capacitance_at_reference,
                       "threshold_voltage": threshold_voltage, "threshold_status": threshold_status,
                       "max_abs_current": max(currents, default=None), "max_reverse_bias": max((p["voltage"] for p in metric_points if p["voltage"] is not None), default=None),
                       "point_count": valid_points, "tracking_error_max": tracking_error,
                       "limiting_suspected": limiting, "k_voltage": k_voltage}
            if raw["kind"] == "IV" and not currents:
                messages.append(f"No {settings['current_channel'].upper()} current values are recorded for this trace.")
            trace = {key: raw[key] for key in ("id", "label", "target", "row", "column", "selection_mode", "kind", "simulation", "filename")}
            plot_points = []
            for point in selected_points:
                if plot_points and plot_points[-1]["sweep_leg"] != point["sweep_leg"]:
                    plot_points.append({**{field: None for field in _NUMERIC_FIELDS}, "voltage": None, "k_factor": None, "inverse_c2": None, "branch": point["branch"], "sweep_leg": point["sweep_leg"]})
                plot_points.append(point)
            trace.update(points=plot_points, metrics=metrics, warnings=list(dict.fromkeys(messages)), readback_available=readback,
                         voltage_source="measured" if use_measured else "command", voltage_polarity=polarity)
            if raw["kind"] == "CV":
                trace["cv_fit"] = fit_depletion(metric_points, settings["cv_fit_windows"], settings["cv_min_r2"])
                calibration = record["session"].get("cv_calibration_status", "unknown")
                trace["cv_fit"].update(calibration_status=calibration,
                    quantity_scope="aggregate_group_candidate" if raw["selection_mode"] in ("row", "column") else "individual_pad_candidate",
                    voltage_source=trace["voltage_source"])
                if calibration in ("unverified", "unknown", "none", "uncalibrated"):
                    trace["warnings"].append(f"C–V calibration status is {calibration}; fit diagnostics do not establish calibrated depletion-voltage accuracy.")
                if raw["selection_mode"] in ("row", "column"):
                    trace["warnings"].append("This Vgl candidate belongs to an aggregate row/column curve, not an individually measured PAD.")
                metrics.update({key: trace["cv_fit"].get(key) for key in ("vgl", "vfd", "vbulk", "fit_window_sensitivity")})
                metrics["cv_fit_status"] = trace["cv_fit"]["status"]
                metrics["max_abs_current"] = None
            traces.append(trace)
        modes = {t["selection_mode"] for t in traces}
        mode = next(iter(modes)) if len(modes) == 1 else "mixed"
        map_mode = "pixel" if mode == "channel" else mode
        observed = {(t["selection_mode"], t["target"]) for t in traces if t["target"] is not None}
        expected = 256 if mode == "channel" else 16 if mode in ("row", "column") else None
        screening = record["session"].get("selection_mode") == "screening"
        if screening:
            expected = 32
            assigned = record["session"].get("screening_current_channel", "unassigned")
            warnings.append("Combined row/column screening contains 32 aggregate groups, not 256 measured pads; it does not satisfy individual-pad QC coverage.")
            if record["session"]["kind"] == "IV" and settings["current_channel"] != assigned:
                warnings.append(f"This screening run assigned {assigned.upper()} to the selected COM group. The analysis is currently displaying {settings['current_channel'].upper()} instead.")
        valid_values = [t["metrics"]["current_at_reference"] for t in traces]
        readback_count = sum(t["readback_available"] for t in traces)
        summary = {"trace_count": len(traces), "point_count": sum(t["metrics"]["point_count"] for t in traces),
                   "current_at_reference_median": _median(valid_values), "capacitance_at_reference_median": _median([t["metrics"]["capacitance_at_reference"] for t in traces]),
                   "threshold_crossing_count": sum(t["metrics"]["threshold_status"] == "crossed" for t in traces),
                   "left_censored_count": sum(t["metrics"]["threshold_status"] == "left_censored" for t in traces),
                   "coverage": len(observed) / expected if expected else None, "observed_targets": len(observed), "expected_targets": expected,
                   "readback_available": readback_count > 0, "readback_trace_count": readback_count,
                   "limiting_suspected_count": sum(t["metrics"]["limiting_suspected"] for t in traces),
                   "simulation_trace_count": sum(t["simulation"] is True for t in traces), **counts}
        if screening:
            summary.update(group_measurements=True, individual_pad_measurements=0)
        values = [{"target": t["target"], "row": t["row"], "column": t["column"], "label": t["label"], "selection_mode": t["selection_mode"],
                   "value": t["metrics"]["capacitance_at_reference"] if t["kind"] == "CV" else t["metrics"]["current_at_reference"],
                   "threshold_voltage": t["metrics"]["threshold_voltage"], "threshold_status": t["metrics"]["threshold_status"], "k_voltage": t["metrics"]["k_voltage"]} for t in traces]
        if not traces:
            warnings.append("This session contains no supported measurement traces for the selected analysis type.")
        session = dict(record["session"])
        kinds = {t["kind"] for t in traces}
        if len(kinds) == 1:
            session["kind"] = next(iter(kinds))
        simulations = {t["simulation"] for t in traces}
        if len(simulations) == 1:
            session["simulation"] = next(iter(simulations))
        session["selection_mode"] = mode
        return {"session": session, "summary": summary, "traces": traces, "map": {"mode": map_mode, "values": values},
                "distribution": [{"label": v["label"], "value": v["value"]} for v in values],
                "cv_analysis": summarize_cv(traces), "warnings": list(dict.fromkeys(warnings))}

    def analyze(self, payload):
        settings = self._settings(payload)
        with self._lock:
            record = self._record(payload.get("session_id"))
            result = self._analyze_record(record, settings)
            comparison_id = payload.get("compare_session_id")
            result["comparison"] = self._analyze_record(self._record(comparison_id), settings) if comparison_id else None
        result["settings"] = settings
        result["reference"] = dict(REFERENCE)
        result["methodology"] = [
            "All calculations are offline. Acquisition files are read without modification and no instruments are contacted.",
            "Currents are stored in A, capacitance in F, resistance in ohm, and voltage in V. Current statistics use magnitudes; signed raw channels are preserved.",
            "The default physical voltage axis is -Vsmu. If measured voltage is absent, recorded requested/bias voltage is explicitly used; no measured readback is invented.",
            "Sweep direction follows requested voltage. All legs remain in acquisition order with gaps between legs. Metrics use the first selected outward/return leg. All-leg plots use first-outward-leg metrics; interpolation never extrapolates or bridges missing samples.",
            "Current onset is an operational threshold sustained for three consecutive samples. An already-high first sample is left-censored; onset is not a physical breakdown measurement.",
            "K = (V/|I|) d|I|/dV follows the adjacent-slope crossing diagnostic in the Torino ETL-site_IV notebook. The first five samples and sign-changing current triples are excluded from candidate finding. The K candidate is a heuristic, not physical breakdown or a QC verdict.",
            "A near-1 mA plateau and more than 5% voltage-tracking loss can flag suspected current limiting. No stored compliance status confirms this interpretation; K candidates are suppressed for flagged traces.",
            "The Torino wafer-specific current limits, temperature correction, expected breakdown window, and pass/fail rules are not applied.",
            "C–V extraction independently adapts the QC-TS notebook's three unweighted straight-line fits to positive 1/C². Vgl is the first intersection; Vfd is the total-bias second intersection and Vbulk is Vfd minus Vgl. User windows or the recorded automatic windows define each result.",
            "Automatic C–V fitting locates the principal rising 1/C² transition and expands the middle window using half the peak adjacent slope. Baseline/tail offsets scale with measured coverage; the notebook's product-specific 15–45 / 45–55 / >55 V windows are not imposed universally. No fitting bridges invalid data gaps.",
            "C–V fit status and window-perturbation sensitivity are diagnostics, not QC acceptance or confidence intervals. Nonpositive C/Rp, sparse middle sampling, low R² and unstable intersections are flagged or unavailable. Available-candidate statistics include explicitly provisional fits.",
            "Row/column Vgl distributions describe aggregate groups. Their additive spatial contrast projection assumes additive voltage shifts and is not a uniquely reconstructed individual-PAD Vgl map or individual-PAD QC measurement.",
            "Rows and columns represent measured aggregate targets. Their currents are not divided among 16 pixels. Missing and unmeasured map cells are not zero or passing measurements.",
            "Browser simulation flags are retained. Legacy raw TXT does not itself establish hardware configuration, compliance settings, or wiring.",
        ]
        return _json_finite(result)

    def import_files(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("files"), list) or not 1 <= len(payload["files"]) <= MAX_FILES:
            raise ValueError(f"Upload between 1 and {MAX_FILES} text measurement files.")
        total, files, seen = 0, [], set()
        for entry in payload["files"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not isinstance(entry.get("content"), str):
                raise ValueError("Each uploaded file must have a name and UTF-8 text content.")
            name, content = entry["name"], entry["content"]
            if not name or len(name) > 220 or name in (".", "..") or "/" in name or "\\" in name or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in name) or name.startswith("."):
                raise ValueError("Uploaded filenames must be safe basenames without paths or control characters.")
            if Path(name).suffix.lower() not in (".txt", ".csv") or name.lower().startswith(_DERIVED_PREFIXES):
                raise ValueError("Upload raw .txt or .csv measurement files, not generated analysis files.")
            if name.casefold() in seen:
                raise ValueError("Uploaded filenames must be unique.")
            seen.add(name.casefold())
            try:
                size = len(content.encode("utf-8"))
            except UnicodeError:
                raise ValueError("Uploaded files must contain valid UTF-8 text.") from None
            if size > MAX_FILE_BYTES:
                raise ValueError("Each uploaded file must be at most 2 MiB.")
            total += size
            if total > MAX_IMPORT_BYTES:
                raise ValueError("The combined uploaded text must be at most 32 MiB.")
            files.append((name, content))
        with self._lock:
            self.import_root.mkdir(parents=True, exist_ok=True)
            if self.import_root.is_symlink():
                raise ValueError("The analysis upload root must not be a symbolic link.")
            directory = self.import_root / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:12])
            directory.mkdir()
            for name, content in files:
                (directory / name).write_text(content, encoding="utf-8")
            metadata = {"sensor_name": str(payload.get("sensor_name") or "Imported measurement" )[:200],
                        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"), "status": "imported", "simulation": None}
            (directory / "import.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
            self.list_sessions()
            session_id = _uid("import:" + str(self.import_root) + ":" + directory.name)
            record = self._registry[session_id]
            traces, warnings, _counts = self._load(record)
            simulations = {trace["simulation"] for trace in traces}
            kinds = {trace["kind"] for trace in traces}
            modes = {trace["selection_mode"] for trace in traces}
            if len(simulations) == 1:
                metadata["simulation"] = next(iter(simulations))
            if len(kinds) == 1:
                metadata["kind"] = next(iter(kinds))
            if len(modes) == 1:
                metadata["selection_mode"] = next(iter(modes))
            (directory / "import.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
            self.list_sessions()
            return {"session_id": session_id, "session": dict(self._registry[session_id]["session"]), "warnings": warnings}


def _json_finite(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _json_finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_finite(item) for item in value]
    return value


def summary_csv(result):
    """Portable, formula-safe metric export, including an optional comparison."""
    output = io.StringIO(newline="")
    fields = ("dataset", "session_id", "sensor_name", "source", "simulation", "kind", "label", "selection_mode", "target", "row", "column",
              "point_count", "current_at_reference_A", "capacitance_at_reference_F", "threshold_voltage_V", "threshold_status", "k_candidate_voltage_V",
              "max_abs_current_A", "max_reverse_bias_V", "tracking_error_max_V", "limiting_suspected", "reference_voltage_V", "threshold_current_A", "voltage_source",
              "current_channel", "requested_voltage_axis", "sweep_branch", "k_threshold", "k_min_voltage_V", "reference_commit", "source_relative_path", "source_filename", "voltage_polarity",
              "vgl_V", "vfd_V", "vbulk_increment_V", "cv_fit_status", "vgl_window_sensitivity_V", "cv_fit_flags", "cv_fit_windows_json", "cv_reference_commit", "frequency_Hz", "ac_level_V", "cv_calibration_status")
    writer = csv.DictWriter(output, fields)
    writer.writeheader()
    settings = result.get("settings", {})
    for dataset, item in (("primary", result), ("comparison", result.get("comparison"))):
        if not item:
            continue
        session = item.get("session", {})
        for trace in item.get("traces", []):
            metrics = trace["metrics"]
            row = {"dataset": dataset, "session_id": session.get("id"), "sensor_name": session.get("sensor_name"), "source": session.get("source"),
                   "simulation": trace.get("simulation"), "kind": trace.get("kind"), "label": trace.get("label"), "selection_mode": trace.get("selection_mode"),
                   "target": trace.get("target"), "row": trace.get("row"), "column": trace.get("column"), "point_count": metrics.get("point_count"),
                   "current_at_reference_A": metrics.get("current_at_reference"), "capacitance_at_reference_F": metrics.get("capacitance_at_reference"),
                   "threshold_voltage_V": metrics.get("threshold_voltage"), "threshold_status": metrics.get("threshold_status"), "k_candidate_voltage_V": metrics.get("k_voltage"),
                   "max_abs_current_A": metrics.get("max_abs_current"), "max_reverse_bias_V": metrics.get("max_reverse_bias"), "tracking_error_max_V": metrics.get("tracking_error_max"),
                   "limiting_suspected": metrics.get("limiting_suspected"), "reference_voltage_V": settings.get("reference_voltage"), "threshold_current_A": settings.get("threshold_current"), "voltage_source": trace.get("voltage_source"),
                   "current_channel": settings.get("current_channel"), "requested_voltage_axis": settings.get("voltage_axis"), "sweep_branch": settings.get("sweep_branch"),
                   "k_threshold": settings.get("k_threshold"), "k_min_voltage_V": settings.get("k_min_voltage"), "reference_commit": result.get("reference", {}).get("commit"),
                   "source_relative_path": session.get("relative_path"), "source_filename": trace.get("filename"), "voltage_polarity": trace.get("voltage_polarity")}
            fit = trace.get("cv_fit", {})
            row.update(vgl_V=fit.get("vgl"), vfd_V=fit.get("vfd"), vbulk_increment_V=fit.get("vbulk"),
                       cv_fit_status=fit.get("status"), vgl_window_sensitivity_V=fit.get("fit_window_sensitivity"),
                       cv_fit_flags="; ".join(fit.get("flags", [])),
                       cv_fit_windows_json=json.dumps(fit["windows"], separators=(",", ":")) if fit else "",
                       cv_reference_commit=result.get("reference", {}).get("cv_commit") if fit else "",
                       frequency_Hz=session.get("frequency"), ac_level_V=session.get("ac_level"),
                       cv_calibration_status=session.get("cv_calibration_status") if fit else "")
            writer.writerow({key: "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value for key, value in row.items()})
    return output.getvalue()
