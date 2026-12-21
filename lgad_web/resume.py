"""Read-only, source-derived checkpoints for interrupted Matrix sweeps.

A complete acquired grid is distinct from recorded output-shutdown completion.
This module never opens instruments or certifies their present physical state.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re

from .config import MAX_POINTS_PER_RUN, normalize_config, voltage_plan


def _run_directory(data_dir, run_id):
    if (not isinstance(run_id, str) or not run_id or len(run_id) > 80
            or any(c not in "0123456789abcdef-" for c in run_id)):
        raise ValueError("Invalid saved run ID.")
    root = Path(data_dir).resolve()
    directory = root / run_id
    if directory.is_symlink() or not directory.is_dir() or directory.resolve().parent != root:
        raise ValueError("The saved source run was not found.")
    return directory


def _snapshot(directory, filename, *, required=True):
    path = directory / filename
    if not path.exists() and not required:
        return None
    if path.is_symlink() or not path.is_file() or path.resolve().parent != directory:
        raise ValueError(f"The saved source run requires a regular {filename} file.")
    return path.read_bytes()


def _rows(raw, filename):
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
        if not reader.fieldnames or not {"selection_mode", "target", "voltage"} <= set(reader.fieldnames):
            raise ValueError(f"The saved {filename} is missing group or voltage columns.")
        if len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError(f"The saved {filename} contains duplicate columns.")
        rows = []
        for row in reader:
            if len(rows) >= MAX_POINTS_PER_RUN:
                raise ValueError(f"The saved {filename} exceeds the acquisition row limit.")
            rows.append(row)
        return rows
    except (UnicodeError, csv.Error) as error:
        raise ValueError(f"The saved {filename} cannot be read.") from error


def saved_target_id(row, selection_mode="screening"):
    """Map one saved observation to its run target without changing its scope.

    Combined screening uses row0..15 / column16..31. Individual Pixel and
    standalone row/column runs retain their own native target identifiers.
    """
    try:
        raw_target = row["target"]
        if isinstance(raw_target, bool) or not isinstance(raw_target, (int, str)):
            raise ValueError("A saved target must be an integer identifier.")
        target = int(raw_target)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("A saved measurement has an invalid target.") from error
    if selection_mode == "screening":
        if not 0 <= target < 16 or row.get("selection_mode") not in ("row", "column"):
            raise ValueError("A saved measurement is not a row/column group observation.")
        global_target = target + (16 if row["selection_mode"] == "column" else 0)
    elif selection_mode in ("channel", "row", "column"):
        limit = 256 if selection_mode == "channel" else 16
        if row.get("selection_mode") != selection_mode or not 0 <= target < limit:
            raise ValueError("Saved target scope disagrees with the source acquisition settings.")
        if row.get("screening_target") not in (None, ""):
            raise ValueError("A standalone saved target must not contain a combined screening target.")
        return target
    else:
        raise ValueError("Unsupported saved Matrix target selection mode.")
    if row.get("screening_target") not in (None, ""):
        try:
            recorded = int(row["screening_target"])
        except (TypeError, ValueError) as error:
            raise ValueError("The saved screening target is invalid.") from error
        if recorded != global_target:
            raise ValueError("Local and global saved screening targets disagree.")
    return global_target


def _group(row):
    """Compatibility alias for the original combined screening identifier."""
    return saved_target_id(row, "screening")


def _finite(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _same_grid(rows, expected):
    return len(rows) == len(expected) and all(
        _finite(row.get("voltage")) is not None
        and math.isclose(float(row["voltage"]), voltage, rel_tol=0, abs_tol=1e-7)
        for row, voltage in zip(rows, expected))


def _check_provenance(row, config):
    if row.get("kind") not in (None, "", config["kind"]):
        raise ValueError("Saved observations contain a different measurement kind.")
    flag = row.get("simulation")
    if flag not in (None, ""):
        if flag.lower() not in ("true", "false", "0", "1"):
            raise ValueError("Saved observations have an invalid simulation marker.")
        if (flag.lower() in ("true", "1")) != (config["mode"] == "simulation"):
            raise ValueError("Saved observation simulation flags disagree with the source run.")
    if config["kind"] == "CV":
        calibration = row.get("calibration_status")
        if calibration not in (None, "") and calibration != config["cv_calibration_status"]:
            raise ValueError("Saved C–V calibration markers disagree with the source settings.")


def _matching_cv_mean(points, raw, samples):
    for index, point in enumerate(points):
        if point.get("samples") not in (None, ""):
            try:
                if int(point["samples"]) != samples:
                    return False
            except (TypeError, ValueError):
                return False
        accepted = raw[index * samples:(index + 1) * samples]
        for field in ("capacitance", "resistance"):
            mean = math.fsum(float(r[field]) / samples for r in accepted)
            if not math.isclose(float(point[field]), mean, rel_tol=1e-9, abs_tol=1e-30):
                return False
    return True


def _completed_events(raw, selection_mode="screening"):
    completed = []
    if raw is None:
        return completed
    try:
        for line in raw.decode("utf-8").splitlines():
            event = json.loads(line)
            message = event.get("message", "")
            row = re.fullmatch(r"Row ([A-P]) acquisition completed", message)
            column = re.fullmatch(r"Column (0[0-9]|1[0-5]) acquisition completed", message)
            pixel = re.fullmatch(r"Channel ([A-P])(0[0-9]|1[0-5]) acquisition completed", message)
            if selection_mode == "channel":
                target = 16 * (ord(pixel[1]) - 65) + int(pixel[2]) if pixel else None
            elif selection_mode == "row":
                target = ord(row[1]) - 65 if row else None
            elif selection_mode == "column":
                target = int(column[1]) if column else None
            else:
                target = ord(row[1]) - 65 if row else int(column[1]) + 16 if column else None
            if target is not None and target not in completed:
                completed.append(target)
    except (UnicodeError, ValueError, TypeError, AttributeError) as error:
        raise ValueError("The saved completion event log cannot be read.") from error
    return completed


def prepare_resume(data_dir, run_id):
    """Derive a new run's remaining targets from immutable saved observations.

    Returns ``{config, provenance}``. All acquisition parameters come from the
    parent, never the current UI/default nominal values. A caller must still
    acquire exclusive hardware ownership and verify zero/OFF before routing.
    """
    directory = _run_directory(data_dir, run_id)
    snapshots = {"meta.json": _snapshot(directory, "meta.json"),
                 "points.csv": _snapshot(directory, "points.csv"),
                 "events.jsonl": _snapshot(directory, "events.jsonl", required=False)}
    try:
        meta = json.loads(snapshots["meta.json"].decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise ValueError("The saved source metadata cannot be read.") from error
    if not isinstance(meta, dict) or meta.get("id") != run_id:
        raise ValueError("The source run ID does not match its saved metadata.")
    if meta.get("status") not in ("failed", "stopped", "interrupted"):
        raise ValueError("Only an inactive interrupted, failed or stopped run can be resumed.")
    original = copy.deepcopy(meta.get("config"))
    if not isinstance(original, dict):
        raise ValueError("The saved source run has no acquisition settings.")
    if (original.get("measurement_system", "matrix") != "matrix"
            or original.get("selection_mode") not in ("screening", "channel", "row", "column")
            or original.get("kind") not in ("IV", "CV")
            or original.get("cv_acquisition", "sweep") != "sweep"):
        raise ValueError("Only Matrix Pixel or row/column I–V/C–V sweeps can be resumed.")
    # Pre-QC-default records are manual sweeps. Never reinterpret their voltage
    # grid using today's default QC profile or supply guessed nominal values.
    original.setdefault("sweep_profile", "manual")
    original.setdefault("measurement_system", "matrix")
    original.setdefault("resume_from", "")
    original = normalize_config(original, allow_resume=bool(original["resume_from"]))
    if meta.get("kind") != original["kind"] or meta.get("mode") != original["mode"]:
        raise ValueError("Saved run metadata and acquisition settings disagree.")
    if meta.get("selection_mode", original["selection_mode"]) != original["selection_mode"]:
        raise ValueError("Saved run target mode and acquisition settings disagree.")
    selection_mode = original["selection_mode"]
    inherited_provenance = meta.get("resume_provenance", meta.get("source_resume", {}))
    inherited_provenance = inherited_provenance if isinstance(inherited_provenance, dict) else {}
    if selection_mode == "screening":
        planned_targets = list(range(32))
    elif original["resume_from"]:
        # Pixel continuation is new, so require its explicit scope lineage. A
        # resumed config contains only remaining targets, while its copied CSV
        # also contains complete targets from earlier generations.
        planned_targets = inherited_provenance.get("planned_targets")
        if not isinstance(planned_targets, list) or not planned_targets:
            raise ValueError("The resumed source is missing its original planned target scope.")
        limit = 256 if selection_mode == "channel" else 16
        if (any(type(target) is not int or not 0 <= target < limit for target in planned_targets)
                or len(planned_targets) != len(set(planned_targets))
                or not set(original["targets"]) <= set(planned_targets)):
            raise ValueError("The resumed source has an invalid planned target scope.")
        planned_targets = sorted(planned_targets)
    else:
        planned_targets = list(original["targets"])
    plan = voltage_plan(original)
    points = _rows(snapshots["points.csv"], "points.csv")
    grouped = {}
    for point in points:
        _check_provenance(point, original)
        target = saved_target_id(point, selection_mode)
        if target not in planned_targets:
            raise ValueError("Saved observations contain a target outside the original planned scope.")
        grouped.setdefault(target, []).append(point)
    accepted_raw = {}
    if original["kind"] == "CV":
        snapshots["readings.csv"] = _snapshot(directory, "readings.csv")
        for reading in _rows(snapshots["readings.csv"], "readings.csv"):
            _check_provenance(reading, original)
            group = saved_target_id(reading, selection_mode)
            if group not in planned_targets:
                raise ValueError("Saved raw readings contain a target outside the original planned scope.")
            if reading.get("valid", "").lower() == "true":
                accepted_raw.setdefault(group, []).append(reading)
    required_fields = ("capacitance", "resistance") if original["kind"] == "CV" else (
        ("current_smu", "current_pau") if original["pau_enabled"] else ("current_smu",))
    acquired = []
    for group in planned_targets:
        rows = grouped.get(group, [])
        complete = _same_grid(rows, plan) and all(
            all(_finite(row.get(field)) is not None for field in required_fields) for row in rows)
        if complete and original["kind"] == "CV":
            raw = accepted_raw.get(group, [])
            raw_grid = [voltage for voltage in plan for _ in range(original["iterations"])]
            complete = _same_grid(raw, raw_grid) and all(
                _finite(row.get("capacitance")) is not None and _finite(row.get("resistance")) is not None
                for row in raw)
            if complete:
                complete = _matching_cv_mean(rows, raw, original["iterations"])
        if complete:
            acquired.append(group)
    remaining = [target for target in planned_targets if target not in acquired]
    if not remaining:
        raise ValueError("The saved source already contains every complete measurement grid.")
    inherited = inherited_provenance.get("safely_finalized_targets", [])
    inherited = [target for target in inherited if type(target) is int and target in planned_targets] if isinstance(inherited, list) else []
    finalized = sorted({target for target in _completed_events(snapshots["events.jsonl"], selection_mode) + inherited if target in acquired})
    config = copy.deepcopy(original)
    config.update(targets=remaining, resume_from=run_id)
    config = normalize_config(config, allow_resume=True)
    provenance = {"parent_run_id": run_id, "parent_status": meta["status"],
                  "parent_created_at": meta.get("created_at"),
                  "source_hashes": {name: hashlib.sha256(data).hexdigest() for name, data in snapshots.items() if data is not None},
                  "source_config": original, "acquired_targets": acquired,
                  "selection_mode": selection_mode, "planned_targets": planned_targets,
                  "remaining_targets": remaining, "safely_finalized_targets": finalized,
                  "acquired_not_finalized_targets": [target for target in acquired if target not in finalized],
                  "reused_point_count": sum(len(grouped[target]) for target in acquired),
                  "planned_points_per_target": len(plan), "source_completed_count": meta.get("completed_count"),
                  "notes": ["Acquired data completeness is separate from historical target finalization.",
                            "Historical completion events do not verify the present hardware output state.",
                            "Verify all sources at 0 V/OFF before routing the first remaining target.",
                            "Only complete saved grids are reused; partial, duplicated or invalid grids are measured again."]}
    return {"config": config, "provenance": provenance}
