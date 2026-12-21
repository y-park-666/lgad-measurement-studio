"""Validated, hardware-independent measurement configuration and voltage plans."""

from copy import deepcopy
from decimal import Decimal, ROUND_CEILING
import math
from pathlib import Path
import unicodedata
from urllib.parse import urlsplit


DEFAULTS = {
    "measurement_system": "matrix",
    "kind": "IV",
    "mode": "simulation",
    "selection_mode": "channel",
    "targets": [0],
    "sensor_name": "test_LC2",
    "start_voltage": 0.0,
    "end_voltage": -100.0,
    "voltage_step": 1.0,
    "sweep_profile": "qc",
    "qc_ugl": None,
    "qc_ufd": None,
    "qc_ubd": None,
    "screening_current_channel": "unassigned",
    "resume_from": "",
    "current_compliance": 1e-3,
    "return_sweep": False,
    "pau_enabled": True,
    "smu_resource": "GPIB0::18::INSTR",
    "pau_resource": "GPIB0::23::INSTR",
    "lcr_resource": "GPIB0::10::INSTR",
    "matrix_uri": "ws://swmgate:8765",
    "result_path": str(Path.home() / "LGAD_measurement" / "result"),
    "ac_level": 0.1,
    "frequency": 10000.0,
    "pad_name": "1",
    "campaign": "LGADtest",
    "iterations": 1,
    "coarse_enabled": False,
    "coarse_start": -50.0,
    "coarse_end": -200.0,
    "coarse_step": 10.0,
    "settle_time": 0.5,
    "startup_delay": 10.0,
    "integration_nplc": 1.0,
    "stop_on_compliance": True,
    "lcr_speed": "MED",
    "lcr_model": "CpRp",
    "cv_acquisition": "sweep",
    "cv_hold_voltages": [-40.0, -50.0, -60.0],
    "cv_hold_readings": 30,
    "cv_hold_interval": 0.1,
    "cv_average_samples": 10,
    "cv_calibration_status": "unverified",
}

MAX_POINTS_PER_TARGET = 20_000
MAX_POINTS_PER_RUN = 1_000_000


def _number(value, label, minimum, maximum, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{label}: Enter a finite number.")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"{label}: Enter a finite number.") from error
    if not math.isfinite(number):
        raise ValueError(f"{label}: Enter a finite number.")
    if number < minimum or number > maximum or (positive and number <= 0):
        interval = f"greater than 0 and no greater than {maximum}" if positive else f"between {minimum} and {maximum}"
        raise ValueError(f"{label}: Enter a value {interval}.")
    return number


def _text(value, label, maximum=1024):
    if not isinstance(value, str):
        raise ValueError(f"{label}: Enter a text value.")
    if any(unicodedata.category(character) in ("Cc", "Cs") for character in value):
        raise ValueError(f"{label}: Control characters and invalid Unicode are not allowed.")
    value = value.strip()
    if len(value) > maximum:
        raise ValueError(f"{label}: The value is too long.")
    return value


def resolve_result_directory(value):
    result_path = _text(value, "Result directory", 4096)
    try:
        path = Path(result_path).expanduser()
        if not path.is_absolute():
            raise ValueError("The result directory must be an absolute path.")
        return path.resolve()
    except (OSError, RuntimeError) as error:
        raise ValueError("Check the result directory.") from error


def _segment(start, end, step):
    """Include the exact endpoint without stepping beyond it."""
    start = Decimal(str(start))
    end = Decimal(str(end))
    step = Decimal(str(step))
    if start == end:
        return [float(start)]
    count = int((abs(end - start) / step).to_integral_value(rounding=ROUND_CEILING))
    if count + 1 > MAX_POINTS_PER_TARGET:
        raise ValueError("A target may contain at most 20,000 measurement points.")
    direction = Decimal(1) if end > start else Decimal(-1)
    points = [float(start + direction * step * index) for index in range(count)]
    points.append(float(end))
    return points


def voltage_plan(config):
    """Build the inclusive outward sweep and optional measured return to 0 V.

    Configurations from ``normalize_config`` are the normal input. This public
    helper also validates its numeric inputs so direct callers cannot trigger
    an unbounded allocation or an invalid voltage plan.
    """
    if config.get("sweep_profile", "manual") == "qc":
        from .sweep import acquisition_schedule
        return [entry["voltage"] for entry in acquisition_schedule(config)]
    if config.get("cv_acquisition") == "stability":
        from .cv_acquisition import cv_acquisition_plan
        return [entry["voltage"] for entry in cv_acquisition_plan(config)]
    single = config.get("measurement_system") == "single_pad"
    maximum = 1000 if single and config.get("kind", "IV") == "IV" else 0
    minimum = -500 if single and config.get("kind") == "CV" else -1000
    start = _number(config["start_voltage"], "Start voltage", minimum, maximum)
    end = _number(config["end_voltage"], "End voltage", minimum, maximum)
    step = _number(config["voltage_step"], "Voltage step", 0.001 if single else 0.1, 1000)
    returning = config.get("return_sweep", False)
    if not isinstance(returning, bool):
        raise ValueError("Return sweep must be true or false.")
    coarse = config.get("coarse_enabled", False)
    if not isinstance(coarse, bool):
        raise ValueError("Coarse region must be true or false.")
    if coarse and single and config.get("kind", "IV") == "IV":
        first = _number(config["coarse_start"], "Coarse start", minimum, maximum)
        last = _number(config["coarse_end"], "Coarse end", minimum, maximum)
        coarse_step = _number(config["coarse_step"], "Coarse step", 0.001, 1000)
        direction = 1 if end >= start else -1
        if not 0 <= direction * (first - start) < direction * (last - start) <= direction * (end - start):
            raise ValueError("The coarse region must be inside the sweep and follow its direction.")
        points = _segment(start, first, step) + _segment(first, last, coarse_step)[1:] + _segment(last, end, step)[1:]
    else:
        points = _segment(start, end, step)
    if returning and end != 0:
        points.extend(_segment(end, 0, step)[1:])
    if len(points) > MAX_POINTS_PER_TARGET:
        raise ValueError("A target may contain at most 20,000 measurement points.")
    return points


def normalize_config(data, *, allow_resume=False):
    """Merge defaults and return a JSON-serializable validated configuration."""
    if not isinstance(data, dict):
        raise ValueError("Measurement settings must be a JSON object.")
    unknown = set(data) - set(DEFAULTS)
    if unknown:
        raise ValueError("Unknown measurement setting: " + ", ".join(sorted(map(str, unknown))))
    config = deepcopy(DEFAULTS)
    config.update(data)
    resume_from = _text(config["resume_from"], "Parent run ID", 80)
    if resume_from:
        if not allow_resume:
            raise ValueError("Resume settings must be prepared from a saved run by the resume endpoint.")
        if any(character not in "0123456789abcdef-" for character in resume_from):
            raise ValueError("Invalid parent run ID.")
        if (config["measurement_system"] != "matrix" or config["selection_mode"] not in ("screening", "channel", "row", "column")
                or config["kind"] not in ("IV", "CV") or config["cv_acquisition"] != "sweep"):
            raise ValueError("Resuming is supported for Matrix Pixel or row/column I–V/C–V sweeps only.")
    config["resume_from"] = resume_from
    if config["kind"] == "CV" and "current_compliance" not in data:
        config["current_compliance"] = 25e-6
    for key, allowed, label in (
        ("measurement_system", ("matrix", "single_pad"), "measurement system"),
        ("kind", ("IV", "CV"), "measurement kind"),
        ("mode", ("simulation", "hardware"), "run mode"),
        ("selection_mode", ("channel", "row", "column", "single", "screening"), "target selection mode"),
        ("sweep_profile", ("manual", "qc"), "sweep profile"),
        ("screening_current_channel", ("unassigned", "pau", "smu"), "screening current channel"),
    ):
        if config[key] not in allowed:
            raise ValueError(f"Invalid {label} setting.")
    single = config["measurement_system"] == "single_pad"
    if single:
        if "selection_mode" not in data:
            config["selection_mode"] = "single"
        if "current_compliance" not in data:
            config["current_compliance"] = 25e-6 if config["kind"] == "CV" else 100e-6
        if config["selection_mode"] != "single" or config["targets"] != [0]:
            raise ValueError("Single-pad acquisition requires the single target [0].")
    elif config["selection_mode"] == "single":
        raise ValueError("Select the single-pad measurement system for a single target.")
    for key in ("return_sweep", "pau_enabled", "coarse_enabled", "stop_on_compliance"):
        if not isinstance(config[key], bool):
            raise ValueError(f"{key}: The value must be true or false.")

    targets = config["targets"]
    if not isinstance(targets, list) or not targets:
        raise ValueError("Select at least one measurement target.")
    limit = 0 if single else 255 if config["selection_mode"] == "channel" else 31 if config["selection_mode"] == "screening" else 15
    if any(isinstance(target, bool) or not isinstance(target, int) or not 0 <= target <= limit for target in targets):
        raise ValueError(f"Measurement targets must be integers from 0 to {limit}.")
    config["targets"] = sorted(set(targets))
    if config["selection_mode"] == "screening":
        if config["targets"] != list(range(32)) and not resume_from:
            raise ValueError("Row/column screening requires all 32 targets: rows 0–15 and columns 16–31.")
        if config["kind"] == "IV":
            if config["screening_current_channel"] == "unassigned":
                raise ValueError("Assign PAU or SMU as the physically connected selected-group current channel before I-V screening.")
            if config["screening_current_channel"] == "pau" and not config["pau_enabled"]:
                raise ValueError("PAU must be enabled when it is the assigned screening current channel.")

    numeric_fields = (
        ("start_voltage", "Start voltage", -500 if single and config["kind"] == "CV" else -1000, 1000 if single and config["kind"] == "IV" else 0, False),
        ("end_voltage", "End voltage", -500 if single and config["kind"] == "CV" else -1000, 1000 if single and config["kind"] == "IV" else 0, False),
        ("voltage_step", "Voltage step", 0.001 if single else 0.1, 1000, False),
        ("current_compliance", "Current compliance", 0, 0.0003 if single and config["kind"] == "IV" else 1, True),
        ("ac_level", "AC level", 0.001, 10, False),
        ("frequency", "Frequency", 1, 10_000_000, False),
        ("coarse_start", "Coarse start", -1000, 1000, False),
        ("coarse_end", "Coarse end", -1000, 1000, False),
        ("coarse_step", "Coarse step", 0.001, 1000, False),
        ("settle_time", "Settling time", 0, 60, False),
        ("startup_delay", "Startup delay", 0, 120, False),
        ("integration_nplc", "Integration time", 0.01, 10, False),
    )
    for key, label, minimum, maximum, positive in numeric_fields:
        config[key] = _number(config[key], label, minimum, maximum, positive=positive)
    for key in ("qc_ugl", "qc_ufd", "qc_ubd"):
        if config[key] is not None:
            config[key] = _number(config[key], key, 0, 1000, positive=True)
    if config["lcr_model"] != "CpRp":
        raise ValueError("The supported LCR equivalent circuit is CpRp (parallel capacitance/resistance).")
    if config["sweep_profile"] == "qc":
        if config["cv_acquisition"] != "sweep":
            raise ValueError("The QC sweep profile cannot be combined with fixed-bias stability comparison.")
        if config["kind"] == "CV":
            if config["frequency"] != 10000:
                raise ValueError("The C-V QC profile requires 10 kHz. Frequency suitability must still be validated for the sensor.")
            if config["ac_level"] >= .6:
                raise ValueError("The C-V QC profile requires an AC amplitude strictly below 0.6 V.")
        from .sweep import acquisition_schedule
        qc_plan = acquisition_schedule(config)
        config["start_voltage"] = 0.0
        config["end_voltage"] = min(entry["voltage"] for entry in qc_plan)
        # The QC schedule owns its segments; manual coarse settings are retained
        # as values but cannot alter the selected recipe.
        config["coarse_enabled"] = False

    sensor_name = _text(config["sensor_name"], "Sensor name", 100)
    if not sensor_name or sensor_name in (".", "..") or "/" in sensor_name or "\\" in sensor_name:
        raise ValueError("Sensor names cannot contain path separators or use '.' or '..'.")
    # Legacy output directories use the portion before a comma as the name.
    if sensor_name.split(",", 1)[0].strip() in ("", ".", ".."):
        raise ValueError("Enter a valid sensor name before the comma.")
    config["sensor_name"] = sensor_name

    for key, label in (("pad_name", "Pad name"), ("campaign", "Campaign")):
        value = _text(config[key], label, 100)
        if not value or value in (".", "..") or "/" in value or "\\" in value:
            raise ValueError(f"{label} cannot be empty or contain path separators.")
        config[key] = value
    if isinstance(config["iterations"], bool) or not isinstance(config["iterations"], int) or not 1 <= config["iterations"] <= 100:
        raise ValueError("Readings per voltage must be an integer from 1 to 100.")
    if config["lcr_speed"] not in ("FAST", "MED", "SLOW"):
        raise ValueError("Select FAST, MED, or SLOW LCR acquisition speed.")
    if config["cv_acquisition"] not in ("sweep", "stability"):
        raise ValueError("Select voltage sweep or fixed-bias stability acquisition.")
    if config["cv_calibration_status"] != "unverified":
        raise ValueError("C–V calibration status must be unverified until a validated calibration workflow is available.")
    for key, label, low, high in (("cv_hold_readings", "Hold readings", 2, 1000),
                                  ("cv_average_samples", "Comparison averaging", 2, 100)):
        if isinstance(config[key], bool) or not isinstance(config[key], int) or not low <= config[key] <= high:
            raise ValueError(f"{label} must be an integer from {low} to {high}.")
    config["cv_hold_interval"] = _number(config["cv_hold_interval"], "Hold reading interval", 0, 60)
    if not isinstance(config["cv_hold_voltages"], list) or not 1 <= len(config["cv_hold_voltages"]) <= 20:
        raise ValueError("Enter between 1 and 20 fixed hold voltages.")
    config["cv_hold_voltages"] = [_number(v, "Hold voltage", -500, 0) for v in config["cv_hold_voltages"]]
    if len(set(config["cv_hold_voltages"])) != len(config["cv_hold_voltages"]):
        raise ValueError("Fixed hold voltages must not repeat.")
    if config["cv_acquisition"] == "stability":
        if single or config["kind"] != "CV" or config["selection_mode"] != "channel" or len(config["targets"]) != 1:
            raise ValueError("Fixed-bias stability comparison requires Matrix C–V and exactly one pixel.")
        if not config["pau_enabled"]:
            raise ValueError("Fixed-bias stability comparison requires the external PAU bias source.")
        if config["return_sweep"]:
            raise ValueError("A return sweep is not used in fixed-bias stability comparison.")
    if single and config["kind"] == "CV":
        if not config["pau_enabled"]:
            raise ValueError("Single-pad C–V requires the external PAU bias source.")
        if config["coarse_enabled"]:
            raise ValueError("A coarse region is available for single-pad I–V only.")
        supported_limit = next((limit for limit in (25e-6, 250e-6, 2.5e-3, 25e-3)
                                if math.isclose(config["current_compliance"], limit, rel_tol=1e-10, abs_tol=0)), None)
        if supported_limit is None:
            raise ValueError("The 6487 bias limit must be 25 µA, 250 µA, 2.5 mA, or 25 mA.")
        config["current_compliance"] = supported_limit
        if config["current_compliance"] == 25e-3 and max(abs(config["start_voltage"]), abs(config["end_voltage"])) > 10:
            raise ValueError("The 6487 25 mA limit is available only within the 10 V source range.")
    if not single and config["kind"] == "CV" and config["pau_enabled"]:
        supported = next((limit for limit in (25e-6, 250e-6, 2.5e-3, 25e-3)
                          if math.isclose(config["current_compliance"], limit, rel_tol=1e-10)), None)
        if supported is None:
            raise ValueError("The 6487 bias limit must be 25 µA, 250 µA, 2.5 mA, or 25 mA.")
        config["current_compliance"] = supported
        peak = max(abs(v) for v in voltage_plan(config))
        if peak > 500:
            raise ValueError("The Keithley 6487 bias range is limited to 500 V.")
        if supported == 25e-3 and peak > 10:
            raise ValueError("The 6487 25 mA limit is available only within the 10 V source range.")

    config["result_path"] = str(resolve_result_directory(config["result_path"]))

    uri = _text(config["matrix_uri"], "Switching matrix address", 2048)
    try:
        parsed_uri = urlsplit(uri)
        valid_uri = parsed_uri.scheme in ("ws", "wss") and parsed_uri.hostname and not parsed_uri.fragment
        valid_port = parsed_uri.port is None or 1 <= parsed_uri.port <= 65535
    except ValueError as error:
        raise ValueError("Enter a valid WebSocket address.") from error
    if not valid_uri or not valid_port or any(character.isspace() for character in uri):
        raise ValueError("Enter a valid WebSocket address.")
    config["matrix_uri"] = uri

    for key in ("smu_resource", "pau_resource", "lcr_resource"):
        value = config[key]
        config[key] = None if value is None else (_text(value, "Instrument resource", 256) or None)
    if config["mode"] == "hardware":
        required = "smu_resource" if config["kind"] == "IV" else "lcr_resource"
        if not config[required]:
            raise ValueError("Enter the instrument resource for hardware acquisition.")
        if config["pau_enabled"] and not config["pau_resource"]:
            raise ValueError("Enter a PAU resource when PAU is enabled.")
    if config["kind"] == "CV" and not config["pau_enabled"] and min(config["start_voltage"], config["end_voltage"]) < -40:
        raise ValueError("The current LCR-only measurement settings require a bias of -40 V or above.")

    points = voltage_plan(config)
    if len(points) * len(config["targets"]) > MAX_POINTS_PER_RUN:
        raise ValueError("A run may contain at most 1,000,000 measurement points. Adjust the voltage step or targets.")
    reads_per_target = (len(points) * config["iterations"] if config["cv_acquisition"] == "sweep" else
                        len(config["cv_hold_voltages"]) * config["cv_hold_readings"] * (3 + config["cv_average_samples"]))
    if (single or config["kind"] == "CV" or config["sweep_profile"] == "qc") and reads_per_target * len(config["targets"]) > MAX_POINTS_PER_RUN:
        raise ValueError("A run may contain at most 1,000,000 readings. Adjust the step or averaging.")
    return config
