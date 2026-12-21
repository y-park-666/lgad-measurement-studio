"""One measurement owner, live snapshots, and durable point-by-point results."""
from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import statistics
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path

from .config import DEFAULTS, normalize_config, voltage_plan


SCHEDULE_NUMERIC_FIELDS = ("step", "settle_time", "max_rate", "voltage_commanded_at", "read_started_at",
                           "read_completed_at", "elapsed_since_command", "screening_target")
SCHEDULE_FIELDS = ("segment",) + SCHEDULE_NUMERIC_FIELDS
CSV_FIELDS = (
    "time", "kind", "simulation", "selection_mode", "target", "voltage",
    "current_smu", "current_pau", "capacitance", "resistance",
) + SCHEDULE_FIELDS + ("voltage_measured", "samples")
SINGLE_CSV_FIELDS = tuple(dict.fromkeys(CSV_FIELDS + ("voltage_measured", "voltage_source", "samples", "pad_name", "campaign", "measurement_system")))
CV_POINT_METADATA = ("voltage_source", "samples", "capacitance_std", "resistance_std",
                     "elapsed_time", "sample_index", "block_index", "settle_time")
CV_CSV_FIELDS = tuple(dict.fromkeys(CSV_FIELDS + CV_POINT_METADATA + ("profile", "lcr_speed", "calibration_status")))
CV_READING_FIELDS = ("time", "kind", "simulation", "selection_mode", "target", "voltage",
                     "voltage_source", "profile", "sample_index", "block_index", "reading_index", "attempt_index",
                     "valid", "capacitance", "resistance", "elapsed_time", "lcr_speed",
                     "settle_time", "raw_response", "error", "calibration_status")
CV_READING_FIELDS = tuple(dict.fromkeys(CV_READING_FIELDS + SCHEDULE_FIELDS))


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class BusyError(RuntimeError):
    pass


class RunManager:
    """Own all tasks, including discovery and reset, under a single busy flag."""

    def __init__(self, data_dir, *, hardware_enabled=False, simulation_delay=0.045):
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.hardware_enabled = hardware_enabled
        self.simulation_delay = simulation_delay
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self._closed = False
        self._writer = None
        self._point_file = None
        self._cv_reading_file = None
        self._cv_reading_writer = None
        self._cv_reading_count = 0
        self._log_file = None
        self._run_dir = None
        self._config = None
        self._point_count = 0
        self._resume_provenance = None
        self._acquired_targets = []
        self._shutdown_verified_targets = []
        self._reused_point_count = 0
        self._reused_reading_count = 0
        self._logs = deque(maxlen=400)
        self._state = {
            "busy": False, "status": "idle", "operation": None, "run_id": None,
            "kind": "IV", "mode": "simulation", "current_target": None,
            "selection_mode": "channel", "targets": [], "sensor_name": "",
            "completed_targets": [], "total_targets": 0, "point_index": 0,
            "total_points": 0, "points": [], "result_path": "", "error": None,
            "started_at": None, "ended_at": None, "devices": {},
            "measurement_system": "matrix", "pad_name": "", "campaign": "", "stop_reason": None,
            "cv_acquisition": "sweep", "cv_calibration_status": "unverified", "cv_reading_count": 0,
            "current_profile": None,
        }
        self._history = self._load_history()
        self.log("Measurement workspace ready. Simulation mode is active.")

    @property
    def engine_available(self):
        from .hardware import engine_available
        return engine_available()

    def _load_history(self):
        history = []
        for path in self.data_dir.glob("*/meta.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(item, dict) or item.get("id") != path.parent.name or not isinstance(item.get("created_at"), str):
                    continue
                if item.get("status") in ("running", "starting", "stopping"):
                    # A process exit is not proof that instrument shutdown succeeded.
                    item["status"] = "interrupted"
                history.append(item)
            except (OSError, ValueError):
                continue
        return sorted(history, key=lambda item: item.get("created_at", ""), reverse=True)[:100]

    def snapshot(self):
        with self.lock:
            state = copy.deepcopy(self._state)
            points = state["points"]
            if len(points) > 1400:
                stride = math.ceil(len(points) / 1400)
                sampled = points[::stride]
                if sampled[-1] != points[-1]:
                    sampled.append(points[-1])
                state["points"] = sampled
            state.update(
                hardware_enabled=self.hardware_enabled,
                engine_available=self.engine_available,
                logs=list(self._logs),
                history=copy.deepcopy(self._history),
                point_count=self._point_count,
            )
            return state

    def log(self, message, level="info"):
        with self.lock:
            item = {"time": timestamp(), "level": level, "message": str(message)}
            self._logs.append(item)
            if self._log_file is not None:
                self._log_file.write(json.dumps(item, ensure_ascii=False) + "\n")
                self._log_file.flush()

    def _check_ready(self, mode):
        if self._closed:
            raise RuntimeError("The server is shutting down.")
        if self._state["busy"]:
            raise BusyError("Wait for the current operation to finish before trying again.")
        if mode not in ("simulation", "hardware"):
            raise ValueError("Select a valid run mode.")
        if mode == "hardware":
            if not self.hardware_enabled:
                raise ValueError("Hardware control is disabled. Start the server with --allow-hardware to enable it.")
            if not self.engine_available:
                raise ValueError("The existing lgad_ivcv measurement engine could not be found.")
            from .hardware import hardware_block_reason
            reason = hardware_block_reason()
            if reason:
                raise BusyError(reason)

    def resistance_status(self):
        with self.lock:
            try:
                self._check_ready("hardware")
            except (RuntimeError, ValueError) as error:
                reason = str(error)
            else:
                reason = None
        return {
            "hardware_enabled": self.hardware_enabled,
            "hardware_allowed": reason is None,
            "hardware_block_reason": reason,
            "default_result_directory": str(self.data_dir.parent / "resistance"),
        }

    def _capture_resistance(self, payload, *, allow_hardware=False):
        from .resistance import create_resistance_result
        from .resistance_output import ResistanceOutput

        output = ResistanceOutput(payload, self.data_dir.parent / "resistance")
        latest = None
        started_at = timestamp()

        def save_reading(result):
            nonlocal latest
            latest = result
            output.save({**result, "status": "running"})

        try:
            result = create_resistance_result(
                payload, allow_hardware=allow_hardware, before_measure=output.prepare, on_reading=save_reading,
            )
        except Exception as error:
            if not output.prepared:
                raise
            if latest is None:
                latest = {
                    "kind": payload.get("kind", "dc"), "mode": payload.get("mode", "simulation"),
                    "sample_name": payload.get("sample_name", ""), "started_at": started_at,
                    "requested_samples": payload.get("samples", 5),
                    "readings": [], "groups": [], "valid_count": 0,
                }
            result = {**latest, "status": "failed", "error": str(error), "completed_at": timestamp()}
        else:
            result = {**result, "status": "completed"}
        return output.save(result)

    def measure_resistance(self, payload):
        if payload.get("mode") != "hardware":
            return self._capture_resistance(payload)
        future = Future()

        def acquire():
            try:
                try:
                    result = self._capture_resistance(payload, allow_hardware=True)
                finally:
                    with self.lock:
                        self._state.update(busy=False, operation=None)
            except Exception as error:
                future.set_exception(error)
            else:
                future.set_result(result)

        with self.lock:
            self._check_ready("hardware")
            self._state.update(busy=True, operation="resistance")
            worker = threading.Thread(target=acquire, name="lgad-resistance", daemon=False)
            try:
                worker.start()
            except RuntimeError:
                self._state.update(busy=False, operation=None)
                raise
            self.thread = worker
        return future.result()

    def resume(self, run_id):
        """Derive a continuation from durable data; clients cannot choose skips."""
        from .resume import prepare_resume
        with self.lock:
            if self._state["busy"]:
                raise BusyError("Wait for the current operation to finish before resuming.")
            prepared = prepare_resume(self.data_dir, run_id)
            return self.start(prepared["config"], _resume_provenance=prepared["provenance"])

    def start(self, payload, *, _resume_provenance=None):
        config = normalize_config(payload, allow_resume=_resume_provenance is not None)
        with self.lock:
            self._check_ready(config["mode"])
            self.stop_event = threading.Event()
            self._config = config
            self._resume_provenance = copy.deepcopy(_resume_provenance)
            self._acquired_targets = []
            self._shutdown_verified_targets = []
            self._reused_point_count = 0
            self._reused_reading_count = 0
            self._point_count = 0
            self._cv_reading_count = 0
            run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
            run_dir = self.data_dir / run_id
            self._run_dir = run_dir
            self._logs.clear()
            self._state.update(
                busy=True, status="starting", operation="measurement", run_id=run_id,
                kind=config["kind"], mode=config["mode"], current_target=None,
                selection_mode=config["selection_mode"], targets=config["targets"], sensor_name=config["sensor_name"],
                completed_targets=[], total_targets=len(config["targets"]), point_index=0,
                total_points=len(voltage_plan(config)), points=[], result_path=str(run_dir),
                error=None, started_at=timestamp(), ended_at=None, devices={},
                measurement_system=config["measurement_system"], pad_name=config["pad_name"],
                campaign=config["campaign"], stop_reason=None,
                cv_acquisition=config.get("cv_acquisition", "sweep"),
                cv_calibration_status=config.get("cv_calibration_status", "unverified"),
                cv_reading_count=0, current_profile=None,
                sweep_profile=config.get("sweep_profile", "manual"),
                screening_current_channel=config.get("screening_current_channel", "unassigned"),
                current_selection_mode=None, current_screening_target=None,
                resume_from=config.get("resume_from", ""), resume_provenance=self._resume_provenance,
                acquired_targets=[], shutdown_verified_targets=[],
                reused_point_count=0,
                export_errors=[], shutdown_errors=[],
            )
            try:
                run_dir.mkdir()
                self._point_file = (run_dir / "points.csv").open("w", encoding="utf-8-sig", newline="")
                self._log_file = (run_dir / "events.jsonl").open("a", encoding="utf-8")
                matrix_cv = config["measurement_system"] == "matrix" and config["kind"] == "CV"
                fields = SINGLE_CSV_FIELDS if config["measurement_system"] == "single_pad" else CV_CSV_FIELDS if matrix_cv else CSV_FIELDS
                fields = tuple(dict.fromkeys(fields + SCHEDULE_FIELDS + ("voltage_measured",)))
                self._writer = csv.DictWriter(self._point_file, fields)
                self._writer.writeheader()
                self._point_file.flush()
                if matrix_cv:
                    self._cv_reading_file = (run_dir / "readings.csv").open("w", encoding="utf-8-sig", newline="")
                    self._cv_reading_writer = csv.DictWriter(self._cv_reading_file, CV_READING_FIELDS)
                    self._cv_reading_writer.writeheader()
                    self._cv_reading_file.flush()
                if self._resume_provenance:
                    self._seed_resume_data()
                self.log("Starting simulated acquisition. No physical instruments will be used." if config["mode"] == "simulation" else "Starting a hardware acquisition session.")
                self._save_meta("starting")
                self._save_checkpoint()
                self.thread = threading.Thread(target=self._run, name="lgad-measurement", daemon=False)
                self.thread.start()
            except Exception as exc:
                self._close_recorders()
                self.thread = None
                self._state.update(busy=False, operation=None, status="failed", error=str(exc), ended_at=timestamp())
                try:
                    self._save_meta("failed")
                except Exception:
                    pass
                self.log(f"Could not start acquisition: {exc}", "error")
                raise
        return self.snapshot()

    def _close_recorders(self):
        handles = (self._point_file, self._log_file, self._cv_reading_file)
        self._writer = self._point_file = self._log_file = None
        self._cv_reading_writer = self._cv_reading_file = None
        errors = []
        for handle in handles:
            if handle is not None:
                try:
                    handle.close()
                except Exception as exc:
                    errors.append(str(exc))
        return errors

    def _seed_resume_data(self):
        """Copy verified acquired targets into this new result, never the parent."""
        from .resume import saved_target_id
        provenance = self._resume_provenance
        parent = self.data_dir / provenance["parent_run_id"]
        acquired = set(provenance["acquired_targets"])
        for filename, writer in (("points.csv", self._writer), ("readings.csv", self._cv_reading_writer)):
            if writer is None:
                continue
            source = parent / filename
            if not source.is_file():
                continue
            expected = provenance["source_hashes"].get(filename)
            actual = hashlib.sha256(source.read_bytes()).hexdigest()
            if expected is None or actual != expected:
                raise ValueError("The source result changed during resume validation.")
            with source.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    target_id = saved_target_id(row, self._config["selection_mode"])
                    if target_id not in acquired:
                        continue
                    writer.writerow({key: row.get(key, "") for key in writer.fieldnames})
                    if filename == "points.csv":
                        self._point_count += 1
                        self._reused_point_count += 1
                    else:
                        self._cv_reading_count += 1
                        self._reused_reading_count += 1
            if hashlib.sha256(source.read_bytes()).hexdigest() != expected:
                raise ValueError("The source result changed while copying resume data.")
        self._point_file.flush()
        if self._cv_reading_file:
            self._cv_reading_file.flush()
        self._state.update(reused_point_count=self._reused_point_count, cv_reading_count=self._cv_reading_count)
        self.log(f"Preserved {self._reused_point_count} points from {len(acquired)} acquired targets in a new result. "
                 f"Resuming only {len(self._config['targets'])} remaining targets; the parent result is unchanged.")

    def _save_meta(self, status):
        if self._run_dir is None:
            return
        config = self._config
        meta = {
            "id": self._state["run_id"], "kind": config["kind"],
            "sensor_name": config["sensor_name"], "status": status,
            "mode": config["mode"], "selection_mode": config["selection_mode"],
            "simulation": config["mode"] == "simulation", "point_count": self._point_count,
            "target_count": len(config["targets"]),
            "completed_count": len(self._state["completed_targets"]),
            "created_at": self._state["started_at"], "ended_at": self._state["ended_at"],
            "result_path": self._state["result_path"], "error": self._state["error"],
            "config": config,
            "measurement_system": config["measurement_system"], "pad_name": config["pad_name"],
            "campaign": config["campaign"], "stop_reason": self._state.get("stop_reason"),
            "cv_acquisition": config.get("cv_acquisition", "sweep"),
            "cv_calibration_status": config.get("cv_calibration_status", "unverified"),
            "cv_reading_count": self._cv_reading_count,
            "sweep_profile": config.get("sweep_profile", "manual"),
            "timing_clock": "Python monotonic seconds; not UTC. Simulation timestamps describe accelerated software execution.",
            "screening": {"group_measurements": config["selection_mode"] == "screening",
                          "individual_pad_measurements": 0 if config["selection_mode"] == "screening" else None,
                          "current_channel": config.get("screening_current_channel", "unassigned")},
            "resume_from": config.get("resume_from", ""),
            "resume_provenance": self._resume_provenance,
            "acquired_targets": list(self._acquired_targets),
            "shutdown_verified_targets": list(self._shutdown_verified_targets),
            "reused_point_count": self._reused_point_count,
            "new_point_count": self._point_count - self._reused_point_count,
            "reused_reading_count": self._reused_reading_count,
            "data_target_count": len(set(self._acquired_targets) | set((self._resume_provenance or {}).get("acquired_targets", []))),
            "export_errors": list(self._state.get("export_errors", [])),
            "shutdown_errors": list(self._state.get("shutdown_errors", [])),
        }
        from .sweep import acquisition_schedule, QC_REFERENCE
        meta["schedule"] = acquisition_schedule(config)
        if config.get("sweep_profile") == "qc":
            meta["qc_reference"] = QC_REFERENCE
        temporary = self._run_dir / "meta.json.tmp"
        temporary.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self._run_dir / "meta.json")
        self._history = [meta] + [item for item in self._history if item["id"] != meta["id"]][:99]

    def _save_checkpoint(self):
        if self._run_dir is None:
            return
        checkpoint = {"run_id": self._state["run_id"], "updated_at": timestamp(),
                      "status": self._state["status"], "config": self._config,
                      "resume_provenance": self._resume_provenance,
                      "acquired_targets": list(self._acquired_targets),
                      "shutdown_verified_targets": list(self._shutdown_verified_targets),
                      "completed_targets": list(self._state["completed_targets"]),
                      "point_count": self._point_count,
                      "current_target": self._state.get("current_screening_target")
                                        if self._config["selection_mode"] == "screening" else self._state["current_target"],
                      "current_target_point_count": self._state["point_index"]}
        temporary = self._run_dir / "checkpoint.json.tmp"
        temporary.write_text(json.dumps(checkpoint, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self._run_dir / "checkpoint.json")

    def emit(self, event, payload):
        with self.lock:
            if event == "log":
                self.log(payload.get("message", ""), payload.get("level", "info"))
            elif event in ("export_error", "shutdown_error"):
                key = "export_errors" if event == "export_error" else "shutdown_errors"
                errors = payload.get("errors") or [payload.get("message") or payload.get("error") or str(payload)]
                for error in errors:
                    if str(error) not in self._state.setdefault(key, []):
                        self._state[key].append(str(error))
                self.log(f"{event}: " + "; ".join(map(str, errors)), "error")
            elif event == "result_path":
                self._state["result_path"] = str(payload["path"])
                self.log(f"Measurement result directory: {payload['path']}")
            elif event == "devices":
                self._state["devices"].update(payload)
            elif event == "target_started":
                self._state.update(current_target=payload["target"], points=[], point_index=0,
                                   current_selection_mode=payload.get("selection_mode", self._config["selection_mode"]),
                                   current_screening_target=payload.get("screening_target"))
                if not self.stop_event.is_set():
                    self._state["status"] = "running"
                self.log(f"{self._target_label(payload['target'], payload.get('selection_mode'))} acquisition started ({payload['index'] + 1}/{payload['total']})")
                self._save_checkpoint()
            elif event == "data_acquired":
                target_id = payload.get("screening_target", payload.get("target"))
                if payload.get("acquired_complete") and target_id not in self._acquired_targets:
                    self._acquired_targets.append(target_id)
                    self._state["acquired_targets"] = list(self._acquired_targets)
                self._save_checkpoint()
            elif event == "target_shutdown_verified":
                target_id = payload.get("screening_target", payload.get("target"))
                if target_id not in self._shutdown_verified_targets:
                    self._shutdown_verified_targets.append(target_id)
                    self._state["shutdown_verified_targets"] = list(self._shutdown_verified_targets)
                self._save_checkpoint()
            elif event == "target_completed":
                completed_id = payload.get("screening_target", payload["target"])
                if completed_id not in self._state["completed_targets"]:
                    self._state["completed_targets"].append(completed_id)
                self.log(f"{self._target_label(payload['target'], payload.get('selection_mode'))} acquisition completed")
                if completed_id not in self._acquired_targets:
                    self._acquired_targets.append(completed_id)
                    self._state["acquired_targets"] = list(self._acquired_targets)
                self._save_checkpoint()
                self._save_meta(self._state["status"])
            elif event == "cv_profile":
                self._state["current_profile"] = payload.get("profile")
                self.log(payload.get("message") or f"C–V profile {payload.get('profile', '')}: {payload.get('voltage', '')} V")
            elif event == "cv_reading":
                if self._cv_reading_writer is None:
                    raise ValueError("Raw C–V readings require a Matrix C–V session.")
                reading = {key: payload.get(key) for key in CV_READING_FIELDS}
                for key in ("target", "voltage", "voltage_source", "sample_index", "block_index", "reading_index",
                            "attempt_index", "capacitance", "resistance", "elapsed_time") + SCHEDULE_NUMERIC_FIELDS:
                    value = reading[key]
                    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
                        raise ValueError(f"Invalid raw C–V response value: {key}")
                if not isinstance(reading["valid"], bool):
                    raise ValueError("A raw C–V reading must record whether it is valid.")
                reading.update(time=payload.get("time") or payload.get("timestamp") or datetime.now().astimezone().isoformat(timespec="microseconds"),
                               kind="CV", simulation=self._config["mode"] == "simulation",
                               selection_mode=payload.get("selection_mode", self._config["selection_mode"]),
                               calibration_status=self._config.get("cv_calibration_status", "unverified"))
                self._cv_reading_writer.writerow(reading)
                self._cv_reading_file.flush()
                self._cv_reading_count += 1
                self._state["cv_reading_count"] = self._cv_reading_count
            elif event == "point":
                point = {key: payload.get(key) for key in ("target", "voltage", "current_smu", "current_pau", "capacitance", "resistance")}
                point.update({key: payload.get(key) for key in SCHEDULE_NUMERIC_FIELDS})
                point["voltage_measured"] = payload.get("voltage_measured")
                point["samples"] = payload.get("samples")
                if self._config["measurement_system"] == "single_pad":
                    point.update(voltage_measured=payload.get("voltage_measured"), voltage_source=payload.get("voltage_source"), samples=payload.get("samples"))
                matrix_cv = self._config["measurement_system"] == "matrix" and self._config["kind"] == "CV"
                if matrix_cv:
                    point.update({key: payload.get(key) for key in CV_POINT_METADATA})
                for key, value in point.items():
                    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
                        raise ValueError(f"Invalid instrument response value: {key}")
                if point["voltage"] is None or point["target"] is None:
                    raise ValueError("The measurement point is missing its voltage or target.")
                point.update(segment=payload.get("segment"), selection_mode=payload.get("selection_mode", self._config["selection_mode"]))
                if matrix_cv:
                    point.update(profile=payload.get("profile", "sweep"), lcr_speed=payload.get("lcr_speed", self._config["lcr_speed"]),
                                 calibration_status=self._config.get("cv_calibration_status", "unverified"))
                point["time"] = timestamp()
                self._state["points"].append(point)
                self._state["point_index"] += 1
                self._point_count += 1
                record = dict(point, kind=self._config["kind"], simulation=self._config["mode"] == "simulation")
                if self._config["measurement_system"] == "single_pad":
                    record.update(pad_name=self._config["pad_name"], campaign=self._config["campaign"], measurement_system="single_pad")
                self._writer.writerow(record)
                self._point_file.flush()

    def _target_label(self, target, selection=None):
        selection = selection or self._config["selection_mode"]
        if selection == "single":
            return f"Pad {self._config['pad_name']}"
        if selection == "row":
            return f"Row {chr(65 + target)}"
        if selection == "column":
            return f"Column {target:02d}"
        return f"Channel {chr(65 + target // 16)}{target % 16:02d}"

    def _run(self):
        from .single_pad import ComplianceStop
        final_status = "failed"
        try:
            if self._config["mode"] == "simulation":
                self._simulate()
            else:
                if self._config["measurement_system"] == "single_pad":
                    from .single_pad import run_measurement
                else:
                    from .hardware import run_measurement
                run_measurement(self._config, self.stop_event, self.emit)
            final_status = "stopped" if self.stop_event.is_set() else "completed"
            self.log("Acquisition stopped. Collected points have been saved." if final_status == "stopped" else "All measurements completed.")
        except ComplianceStop as exc:
            with self.lock:
                self._state["stop_reason"] = str(exc)
            self.log(f"Sweep ended at the current limit. {exc}")
            final_status = "completed"
        except Exception as exc:
            with self.lock:
                self._state["error"] = str(exc) or type(exc).__name__
            self.log(f"Acquisition failed: {exc}. Collected points are preserved in the CSV.", "error")
        finally:
            with self.lock:
                self._state.update(status=final_status, ended_at=timestamp())
                try:
                    close_errors = self._close_recorders()
                    if close_errors:
                        self._state.update(status="failed", error="Could not close result files: " + "; ".join(close_errors))
                        self.log(self._state["error"], "error")
                    self._save_meta(self._state["status"])
                    self._save_checkpoint()
                except Exception as exc:
                    self._state["status"] = "failed"
                    self._state["error"] = f"Could not save result metadata: {exc}"
                    self.log(self._state["error"], "error")
                finally:
                    self._close_recorders()
                    self._state.update(busy=False, operation=None)

    def _simulate(self):
        config = self._config
        resources = {
            "smu": config["smu_resource"], "pau": config["pau_resource"], "lcr": config["lcr_resource"],
        }
        self.emit("devices", {**{name: {"resource": resource, "identity": "Simulation", "status": "simulated"} for name, resource in resources.items()}, "gateway": {"status": "simulated"}, "pico": {"status": "simulated"}})
        if config["measurement_system"] == "matrix" and config["kind"] == "CV":
            self._simulate_matrix_cv()
            return
        from .sweep import acquisition_schedule
        plan = acquisition_schedule(config)
        for index, target_id in enumerate(config["targets"]):
            if self.stop_event.is_set():
                break
            group = self._simulation_group(target_id)
            target = group["target"]
            self.emit("target_started", dict(group, index=index, total=len(config["targets"])))
            for position, step in enumerate(plan):
                commanded_at = time.monotonic()
                if self.stop_event.wait(self.simulation_delay):
                    break
                voltage = step["voltage"]
                magnitude = abs(voltage)
                scale = 16 if group["selection_mode"] in ("row", "column") else 1
                leakage = (0.025 + target * 0.0002 + magnitude * 0.003 + max(magnitude - 65, 0) ** 2 * 0.0004) * 1e-9 * scale
                noise = math.sin(position * 0.7 + target) * 0.003e-9
                values = {
                    "current_smu": -(leakage * 1.06 + 0.02e-9 + noise),
                    "current_pau": -(leakage + noise) if config["pau_enabled"] else None,
                    "capacitance": (4.2 + 13.0 / math.sqrt(1 + magnitude / 3)) * 1e-12 * scale,
                    "resistance": 2e9 / (1 + magnitude / 45) / scale,
                }
                if config["kind"] == "IV":
                    values.update(capacitance=None, resistance=None)
                else:
                    values["current_smu"] = None
                if config["measurement_system"] == "single_pad":
                    values.update(voltage_measured=voltage if config["kind"] == "IV" else None, samples=config["iterations"])
                else:
                    values["samples"] = config["iterations"] if config.get("sweep_profile") == "qc" else 1
                read_at = time.monotonic()
                metadata = {key: step.get(key) for key in ("segment", "step", "settle_time", "max_rate")}
                metadata.update(voltage_commanded_at=commanded_at, read_started_at=read_at,
                                read_completed_at=read_at, elapsed_since_command=read_at - commanded_at)
                self.emit("point", dict(values, **group, voltage=voltage, **metadata))
            if self.stop_event.is_set():
                break
            self.emit("target_completed", dict(group, index=index, total=len(config["targets"])))

    def _simulation_group(self, target):
        if self._config["selection_mode"] == "screening":
            return {"target": target % 16, "selection_mode": "row" if target < 16 else "column", "screening_target": target}
        return {"target": target, "selection_mode": self._config["selection_mode"]}

    def _simulate_matrix_cv(self):
        """Exercise the same acquisition schedule and raw/mean CSV contracts offline."""
        from .cv_acquisition import cv_acquisition_plan
        config = self._config
        plan = cv_acquisition_plan(config)
        self.log("C–V simulation uses synthetic settling and noise; it does not predict hardware improvement.")
        from .sweep import acquisition_schedule
        schedule = acquisition_schedule(config) if config.get("cv_acquisition") != "stability" else None
        for index, target_id in enumerate(config["targets"]):
            if self.stop_event.is_set():
                break
            group = self._simulation_group(target_id)
            target = group["target"]
            self.emit("target_started", dict(group, index=index, total=len(config["targets"])))
            block_elapsed = 0.0
            for position, step in enumerate(plan):
                commanded_at = time.monotonic()
                if self.stop_event.is_set():
                    break
                if step["block_start"]:
                    block_elapsed = step["settle_time"]
                    self.emit("cv_profile", {"profile": step["profile"], "voltage": step["voltage"]})
                elif config.get("cv_acquisition") != "stability":
                    block_elapsed = step["settle_time"]
                else:
                    block_elapsed += step["hold_interval"]
                capacitances, resistances = [], []
                magnitude = abs(step["voltage"])
                scale = 16 if group["selection_mode"] in ("row", "column") else 1
                base_c = (4.2 + 13.0 / math.sqrt(1 + magnitude / 3)) * 1e-12 * scale
                base_r = 2e9 / (1 + magnitude / 45) / scale
                period = {"FAST": 0.108, "MED": 0.253, "SLOW": 0.445}[step["lcr_speed"]]
                metadata = {key: schedule[position].get(key) for key in ("segment", "step", "settle_time", "max_rate")} if schedule else {}
                for reading_index in range(step["samples"]):
                    read_started = time.monotonic()
                    if self.stop_event.wait(self.simulation_delay):
                        break
                    block_elapsed += period
                    noise = math.sin((position * 11 + reading_index * 7 + target) * 1.7)
                    noise_scale = 0.04 if step["lcr_speed"] == "SLOW" else 0.08
                    transient = 0.18 * math.exp(-block_elapsed / 0.8)
                    c = base_c * (1 + transient + noise * noise_scale)
                    r = base_r * (1 + noise * noise_scale)
                    capacitances.append(c)
                    resistances.append(r)
                    read_completed = time.monotonic()
                    self.emit("cv_reading", {**metadata, **group, "voltage": step["voltage"], "voltage_source": step["voltage"],
                              "voltage_commanded_at": commanded_at, "read_started_at": read_started,
                              "read_completed_at": read_completed, "elapsed_since_command": read_completed - commanded_at,
                              "profile": step["profile"], "sample_index": step["sample_index"],
                              "block_index": step["block_index"], "reading_index": reading_index + 1, "attempt_index": 1, "valid": True,
                              "capacitance": c, "resistance": r, "elapsed_time": block_elapsed,
                              "lcr_speed": step["lcr_speed"], "settle_time": step["settle_time"],
                              "raw_response": f"{c:.12g},{r:.12g}"})
                if self.stop_event.is_set() or len(capacitances) != step["samples"]:
                    break
                read_at = time.monotonic()
                metadata.update(voltage_commanded_at=commanded_at, read_started_at=commanded_at,
                                read_completed_at=read_at, elapsed_since_command=read_at - commanded_at)
                self.emit("point", {**group, "voltage": step["voltage"], "voltage_source": step["voltage"],
                          "current_smu": None, "current_pau": -0.1e-9 * scale if config["pau_enabled"] else None,
                          "capacitance": statistics.mean(capacitances), "resistance": statistics.mean(resistances),
                          "samples": len(capacitances), "capacitance_std": statistics.stdev(capacitances) if len(capacitances) > 1 else None,
                          "resistance_std": statistics.stdev(resistances) if len(resistances) > 1 else None,
                          "elapsed_time": block_elapsed, "profile": step["profile"], "sample_index": step["sample_index"],
                          "block_index": step["block_index"], "lcr_speed": step["lcr_speed"], "settle_time": step["settle_time"], **metadata})
            if not self.stop_event.is_set():
                self.emit("target_completed", dict(group, index=index, total=len(config["targets"])))

    def stop(self):
        with self.lock:
            if self._state["busy"] and self._state["operation"] == "measurement":
                self.stop_event.set()
                self._state["status"] = "stopping"
                self.log("Stop requested. Waiting for output shutdown and file saving to finish.", "warning")
        return self.snapshot()

    def auxiliary(self, operation, payload):
        if operation not in ("discover", "matrix"):
            raise ValueError("Unsupported operation.")
        if not isinstance(payload, dict):
            raise ValueError("A JSON object is required.")
        mode = payload.get("mode", "simulation")
        if operation == "discover" and payload.get("instrument") not in ("smu", "pau", "lcr"):
            raise ValueError("Select an instrument to discover.")
        if operation == "matrix" and payload.get("action") not in ("status", "reset"):
            raise ValueError("Select a matrix operation.")
        payload = dict(payload)
        if operation == "discover":
            key = payload["instrument"] + "_resource"
            payload["resource"] = normalize_config({"sweep_profile": "manual", key: payload.get("resource")})[key]
        else:
            payload["matrix_uri"] = normalize_config({"sweep_profile": "manual", "matrix_uri": payload.get("matrix_uri", DEFAULTS["matrix_uri"])})["matrix_uri"]
        with self.lock:
            self._check_ready(mode)
            self._state.update(busy=True, operation=operation, status="checking", error=None, mode=mode)
            try:
                self.thread = threading.Thread(target=self._auxiliary_run, args=(operation, dict(payload)), name="lgad-" + operation, daemon=False)
                self.thread.start()
            except Exception as exc:
                self.thread = None
                self._state.update(busy=False, operation=None, status="failed", error=str(exc))
                self.log(f"Could not start the connection operation: {exc}", "error")
                raise
        return self.snapshot()

    def _auxiliary_run(self, operation, payload):
        final_status = "idle"
        try:
            simulation = payload.get("mode", "simulation") == "simulation"
            if simulation:
                if operation == "discover":
                    instrument = payload["instrument"]
                    resource = payload.get("resource") or DEFAULTS[instrument + "_resource"]
                    result = {instrument: {"resource": resource, "identity": "Simulation · " + instrument.upper(), "status": "simulated"}}
                else:
                    result = {"gateway": {"status": "simulated"}, "pico": {"status": "simulated"}}
                self.log("Simulated connection check completed. No physical device commands were sent.")
            else:
                from .hardware import discover, matrix_action
                if operation == "discover":
                    result = {payload["instrument"]: discover(payload["instrument"], payload.get("resource"))}
                else:
                    uri = str(payload.get("matrix_uri", "")).strip()
                    from urllib.parse import urlsplit
                    parsed = urlsplit(uri)
                    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
                        raise ValueError("Check the matrix WebSocket address.")
                    result = matrix_action(payload["action"], uri)
                self.log("Instrument discovery completed." if operation == "discover" else "Switching matrix operation completed.")
            with self.lock:
                result.pop("message", None)
                self._state["devices"].update(result)
        except Exception as exc:
            final_status = "failed"
            with self.lock:
                self._state["error"] = str(exc) or type(exc).__name__
                if operation == "discover":
                    self._state["devices"][payload["instrument"]] = {"resource": payload.get("resource"), "status": "error"}
                else:
                    self._state["devices"].update(gateway={"status": "error"}, pico={"status": "unknown"})
            self.log(str(exc), "error")
        finally:
            with self.lock:
                self._state.update(busy=False, operation=None, status=final_status)

    def result_file(self, run_id, filename="points.csv"):
        if not isinstance(run_id, str) or not run_id or any(c not in "0123456789abcdef-" for c in run_id):
            raise FileNotFoundError("Result not found.")
        if filename not in ("points.csv", "meta.json", "readings.csv"):
            raise FileNotFoundError("Result not found.")
        path = self.data_dir / run_id / filename
        if not path.is_file() or path.resolve().parent.parent != self.data_dir:
            raise FileNotFoundError("Result not found.")
        return path

    def shutdown(self, timeout=15):
        with self.lock:
            self._closed = True
        self.stop()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            return not thread.is_alive()
        return True
