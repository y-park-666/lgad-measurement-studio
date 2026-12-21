"""WK43100 DC and biased AC resistance readings for the browser workspace."""

from contextlib import closing, contextmanager, ExitStack
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import importlib
import math
from statistics import median
import time

from .hardware import _hardware_session
from .transport import (
    configure_command_termination,
    identity_unverified,
    install_backend_transport,
    resynchronize_input,
)


LCR_RESOURCE = "GPIB0::6::INSTR"
_FUNCTIONS = ("C", "L", "X", "B", "Z", "Y", "Q", "D", "R", "G", "A")
_RDC = len(_FUNCTIONS)
_FUNCTION_1 = (*_FUNCTIONS, "RDC")
_FUNCTION_2 = (*_FUNCTIONS, "OFF")
_RS_FUNCTION = _FUNCTIONS.index("R")
_OFF_FUNCTION = _FUNCTION_2.index("OFF")
_AC_BIAS_POINTS_V = (0.0, 0.5)
_AC_SETTLE_S = 0.5


@dataclass(frozen=True)
class _Settings:
    function_1: int
    drive_level_v: float
    range_code: int
    function_2: int | None = None
    frequency_hz: float | None = None


def _query(lcr, command, *, allow_empty=False):
    if identity_unverified(lcr) and resynchronize_input(lcr) is not True:
        raise RuntimeError("Could not verify the WK43100 response stream.")
    time.sleep(0.025)
    reply = str(lcr.query(command)).strip()
    if not reply and not allow_empty:
        raise RuntimeError(f"WK43100 returned an empty response to {command}.")
    return reply


def _write(lcr, command):
    if identity_unverified(lcr):
        raise RuntimeError("WK43100 communication must be verified before changing settings.")
    lcr.write(command)
    time.sleep(0.1)


def _require_bias_off(lcr):
    response = _query(lcr, ":MEAS:BIAS-STAT?")
    try:
        values = [float(part) for part in response.split(",")]
    except ValueError:
        values = []
    if values != [0.0, 0.0]:
        raise RuntimeError(f"WK43100 internal bias OFF/0 V was not confirmed ({response!r}).")


def _read_settings(lcr):
    function_1 = int(_query(lcr, ":MEAS:FUNC1?"))
    level = float(_query(lcr, ":MEAS:LEV?"))
    range_code = int(_query(lcr, ":MEAS:RANGE?"))
    if function_1 not in range(len(_FUNCTION_1)) or range_code not in range(8) or not math.isfinite(level):
        raise RuntimeError("WK43100 returned an unsupported measurement configuration.")
    if function_1 == _RDC:
        return _Settings(function_1, level, range_code)
    function_2 = int(_query(lcr, ":MEAS:FUNC2?"))
    frequency = float(_query(lcr, ":MEAS:FREQ?"))
    if function_2 not in range(len(_FUNCTION_2)) or not math.isfinite(frequency):
        raise RuntimeError("WK43100 returned an unsupported AC measurement configuration.")
    return _Settings(function_1, level, range_code, function_2, frequency)


def _restore_settings(lcr, identity, original):
    try:
        if _query(lcr, "*IDN?") != identity:
            raise RuntimeError("WK43100 identity readback changed.")
        current = _read_settings(lcr)
        if current == original:
            return
        if current.function_1 != original.function_1:
            _write(lcr, f":MEAS:FUNC1 {_FUNCTION_1[original.function_1]}")
            current = _read_settings(lcr)
            if current.function_1 != original.function_1:
                raise RuntimeError("The original measurement function did not verify.")
        if current.function_2 != original.function_2:
            _write(lcr, f":MEAS:FUNC2 {_FUNCTION_2[original.function_2]}")
        if current.frequency_hz != original.frequency_hz:
            _write(lcr, f":MEAS:FREQ {original.frequency_hz:.9g}")
        if current.drive_level_v != original.drive_level_v:
            _write(lcr, f":MEAS:LEV {original.drive_level_v:.9g}")
        if current.range_code != original.range_code:
            _write(lcr, f":MEAS:RANGE {original.range_code or 'AUTO'}")
        if _read_settings(lcr) != original:
            raise RuntimeError("Measurement settings differ from their initial readbacks.")
    except Exception as error:
        raise RuntimeError(f"Could not verify restoration of WK43100 settings: {error}") from error


def _reading(index, raw):
    fields = [part.strip() for part in raw.split(",")]
    status = "invalid"
    value = None
    if len(fields) <= 2 and not any(fields[1:]):
        token = fields[0]
        if token.upper().replace("\\", "/") in {"O/R", "OL", "OVERLOAD", "OVLD"}:
            status = "overrange"
        else:
            try:
                number = float(token)
            except ValueError:
                pass
            else:
                if math.isfinite(number) and abs(number) < 1e30 and number != -1e-30:
                    status, value = "ok", number
    return {"index": index, "resistance_ohm": value, "status": status, "raw": raw}


@contextmanager
def _open_wk43100():
    with _hardware_session():
        backend_module = importlib.import_module("lgad_ivcv.inst.backend")
        with closing(backend_module.InstrumentBackend()) as backend:
            install_backend_transport(backend)
            lcr = backend.open_resource(LCR_RESOURCE)
            if configure_command_termination(lcr) is not True:
                raise RuntimeError("Could not configure WK43100 GPIB command termination.")
            identity = _query(lcr, "*IDN?")
            parts = [part.strip().upper() for part in identity.split(",")]
            if parts[:2] != ["WAYNE KERR", "43100"]:
                raise RuntimeError(f"Expected a WK43100 at {LCR_RESOURCE}, received {identity!r}.")
            yield lcr, identity


def _measure_hardware(drive_level, count):
    with _open_wk43100() as (lcr, identity):
        _require_bias_off(lcr)
        if _query(lcr, ":MEAS:NUM-OF-TESTS?") != "1":
            raise RuntimeError("Select one-test mode on the WK43100 before measuring DC resistance.")

        original = _read_settings(lcr)
        readings = []
        with ExitStack() as rollback:
            rollback.callback(_require_bias_off, lcr)
            rollback.callback(_restore_settings, lcr, identity, original)
            dc_settings = original
            if original.function_1 != _RDC:
                _write(lcr, ":MEAS:FUNC1 RDC")
                dc_settings = _read_settings(lcr)
                if dc_settings.function_1 != _RDC:
                    raise RuntimeError("The WK43100 did not confirm selection of DC resistance.")
                # The meter retains a separate DC level when returning to AC.
                rollback.callback(_restore_settings, lcr, identity, dc_settings)
            if dc_settings.drive_level_v != drive_level:
                _write(lcr, f":MEAS:LEV {drive_level}")
            if dc_settings.range_code != 0:
                _write(lcr, ":MEAS:RANGE AUTO")
            if _read_settings(lcr) != _Settings(_RDC, drive_level, 0):
                raise RuntimeError("WK43100 DC resistance, drive level, or Auto range did not verify.")
            for index in range(1, count + 1):
                raw = _query(lcr, ":MEAS:TRIG?", allow_empty=True)
                readings.append(_reading(index, raw))
                if index < count:
                    time.sleep(0.12)
    return identity, readings


def _summarize(readings):
    valid = [entry["resistance_ohm"] for entry in readings if entry["status"] == "ok"]
    return {
        "valid_count": len(valid),
        "median_ohm": median(valid) if valid else None,
        "min_ohm": min(valid) if valid else None,
        "max_ohm": max(valid) if valid else None,
    }


def _timestamp():
    return datetime.now().astimezone().isoformat()


def _read_bias_setpoint(lcr):
    response = _query(lcr, ":MEAS:V-BIAS?")
    try:
        value = float(response)
    except ValueError as error:
        raise RuntimeError(f"Invalid WK43100 internal bias setpoint: {response!r}.") from error
    if not math.isfinite(value):
        raise RuntimeError(f"Invalid WK43100 internal bias setpoint: {response!r}.")
    return value


def _require_bias_setpoint(lcr, requested):
    value = _read_bias_setpoint(lcr)
    if not math.isclose(value, requested, abs_tol=1e-6, rel_tol=0):
        raise RuntimeError(f"WK43100 bias setpoint {value:g} V did not verify for {requested:g} V.")
    return value


def _read_circuit(lcr):
    response = _query(lcr, ":MEAS:EQU-CCT?")
    if response not in ("0", "1"):
        raise RuntimeError(f"Invalid WK43100 equivalent circuit: {response!r}.")
    return "SER" if response == "1" else "PAR"


def _configure_ac(lcr, settings, circuit, frequency, drive):
    changes = (
        (settings.function_2 != _OFF_FUNCTION, ":MEAS:FUNC2 OFF"),
        (settings.function_1 != _RS_FUNCTION, ":MEAS:FUNC1 R"),
        (circuit != "SER", ":MEAS:EQU-CCT SER"),
        (settings.range_code != 0, ":MEAS:RANGE AUTO"),
        (settings.frequency_hz != frequency, f":MEAS:FREQ {frequency}"),
        (settings.drive_level_v != drive, f":MEAS:LEV {drive:.9g}"),
    )
    for needed, command in changes:
        if needed:
            _write(lcr, command)
    _verify_ac(lcr, frequency, drive)


def _verify_ac(lcr, frequency, drive):
    if _read_settings(lcr) != _Settings(_RS_FUNCTION, drive, 0, _OFF_FUNCTION, frequency) or _read_circuit(lcr) != "SER":
        raise RuntimeError("WK43100 AC frequency, level, range, or series resistance settings did not verify.")


def _disable_bias(lcr, identity):
    for attempt in range(2):
        try:
            if _query(lcr, "*IDN?") != identity:
                raise RuntimeError("WK43100 identity readback changed.")
            _write(lcr, ":MEAS:BIAS OFF")
            _require_bias_off(lcr)
            return
        except Exception as error:
            if attempt == 1:
                raise RuntimeError(f"WK43100 bias shutdown could not be verified: {error}") from error
            time.sleep(0.15)


def _finish_ac(lcr, identity, original, ac_settings, ac_circuit):
    _disable_bias(lcr, identity)
    try:
        if _read_bias_setpoint(lcr) != 0:
            _write(lcr, ":MEAS:V-BIAS 0V")
            _require_bias_setpoint(lcr, 0)
    finally:
        _require_bias_off(lcr)
        if ac_settings is not None:
            _restore_settings(lcr, identity, ac_settings)
            if _read_circuit(lcr) != ac_circuit:
                _write(lcr, f":MEAS:EQU-CCT {ac_circuit}")
                if _read_circuit(lcr) != ac_circuit:
                    raise RuntimeError("The original WK43100 equivalent circuit did not verify.")
        if original != ac_settings:
            _restore_settings(lcr, identity, original)
    _require_bias_off(lcr)


def _add_ac_reading(result, group, index, raw, on_reading):
    group["readings"].append({**_reading(index, raw), "timestamp": _timestamp()})
    group.update(_summarize(group["readings"]))
    if on_reading is not None:
        on_reading(deepcopy(result))


def _measure_ac_hardware(result, on_reading):
    with _open_wk43100() as (lcr, identity):
        _require_bias_off(lcr)
        if _query(lcr, ":MEAS:NUM-OF-TESTS?") != "1":
            raise RuntimeError("Select one-test mode on the WK43100 before measuring AC resistance.")
        result["instrument"] = identity
        original = _read_settings(lcr)
        ac_settings = ac_circuit = None
        pending_readings = False
        try:
            if original.function_1 == _RDC:
                _write(lcr, ":MEAS:FUNC1 R")
            current = _read_settings(lcr)
            if current.function_1 == _RDC:
                raise RuntimeError("The WK43100 did not switch to AC resistance mode.")
            ac_circuit = _read_circuit(lcr)
            ac_settings = current
            _read_bias_setpoint(lcr)
            _configure_ac(lcr, ac_settings, ac_circuit, result["frequency_hz"], result["ac_drive_v"])
            _write(lcr, ":MEAS:BIAS VINT")
            _require_bias_off(lcr)
            # A readback of zero alone cannot distinguish a programmable source
            # from firmware that ignores the setpoint command. Prove nonzero
            # programming with the output disabled before enabling either point.
            highest_bias = _AC_BIAS_POINTS_V[-1]
            _write(lcr, f":MEAS:V-BIAS {highest_bias:g}V")
            _require_bias_off(lcr)
            _require_bias_setpoint(lcr, highest_bias)
            for group in result["groups"]:
                requested = group["bias_requested_v"]
                _write(lcr, f":MEAS:V-BIAS {requested:g}V")
                _require_bias_off(lcr)
                _require_bias_setpoint(lcr, requested)
                _write(lcr, ":MEAS:BIAS ON")
                if _query(lcr, ":MEAS:BIAS-STAT?").replace(" ", "") != "1,0":
                    raise RuntimeError("The WK43100 internal bias ON status did not verify.")
                group["bias_setpoint_v"] = _require_bias_setpoint(lcr, requested)
                time.sleep(_AC_SETTLE_S)
                _verify_ac(lcr, result["frequency_hz"], result["ac_drive_v"])
                for index in range(1, result["requested_samples"] + 1):
                    raw = _query(lcr, ":MEAS:TRIG?", allow_empty=True)
                    _add_ac_reading(result, group, index, raw, None)
                    pending_readings = True
                    if index < result["requested_samples"]:
                        time.sleep(0.12)
                _disable_bias(lcr, identity)
                pending_readings = False
                # Save after bias is off, so a slow or unavailable folder
                # cannot extend the time that voltage is applied to the sample.
                if on_reading is not None:
                    on_reading(deepcopy(result))
        finally:
            _finish_ac(lcr, identity, original, ac_settings, ac_circuit)
            if pending_readings and on_reading is not None:
                on_reading(deepcopy(result))
    result.update(settings_restored=True, internal_bias_off=True)


def _ac_conditions(payload):
    frequency = payload.get("frequency_hz", 1000)
    if type(frequency) is not int or not 20 <= frequency <= 1_000_000:
        raise ValueError("WK43100 frequency must be a whole number between 20 Hz and 1 MHz.")
    step = next(step for ceiling, step in ((1000, 5), (10_000, 50), (100_000, 500),
                                           (1_000_000, 5000)) if frequency <= ceiling)
    if frequency % step:
        raise ValueError(f"At this frequency, enter a multiple of {step} Hz.")
    drive = payload.get("ac_drive_v", 0.01)
    if (type(drive) not in (int, float) or not 0.01 <= drive <= 0.10
            or not math.isclose(drive * 100, round(drive * 100), abs_tol=1e-9, rel_tol=0)):
        raise ValueError("Enter an AC drive from 10 to 100 mVrms in 10 mV steps.")
    return frequency, drive


def _create_ac_result(payload, result, before_measure, on_reading):
    frequency, drive = _ac_conditions(payload)
    hardware = result["mode"] == "hardware"
    result.update(kind="ac_bias", frequency_hz=frequency, ac_drive_v=drive, equivalent_circuit="series",
                  settle_s=_AC_SETTLE_S, settings_restored=None, internal_bias_off=None, completed_at=None,
                  groups=[{"bias_requested_v": bias, "bias_setpoint_v": None, "readings": [], **_summarize([])}
                          for bias in _AC_BIAS_POINTS_V])
    if before_measure is not None:
        before_measure()
    if hardware:
        try:
            _measure_ac_hardware(result, on_reading)
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError(f"WK43100 AC resistance acquisition failed: {error}") from error
    else:
        for group in result["groups"]:
            bias = group["bias_requested_v"]
            group["bias_setpoint_v"] = bias
            for index in range(1, result["requested_samples"] + 1):
                value = 1000 + bias * 40 + 0.35 * math.sin(index)
                _add_ac_reading(result, group, index, f"{value:.6f},", on_reading)
    result["completed_at"] = _timestamp()
    return result


def create_resistance_result(payload, *, allow_hardware=False, before_measure=None, on_reading=None):
    """Acquire one finite batch without changing the surrounding I–V/C–V recipe."""
    if not isinstance(payload, dict):
        raise ValueError("A JSON object is required.")
    mode = payload.get("mode", "simulation")
    if mode not in ("simulation", "hardware"):
        raise ValueError("Choose simulation or hardware mode.")
    kind = payload.get("kind", "dc")
    if kind not in ("dc", "ac_bias"):
        raise ValueError("Choose DC resistance or biased AC resistance.")
    count = payload.get("samples", 5)
    if type(count) is not int or not 1 <= count <= 20:
        raise ValueError("Enter a whole number of samples from 1 to 20.")
    sample_name = payload.get("sample_name", "")
    if not isinstance(sample_name, str) or len(sample_name) > 100:
        raise ValueError("The sample name must be at most 100 characters.")

    hardware = mode == "hardware"
    result = {"mode": mode, "sample_name": sample_name.strip(), "requested_samples": count,
              "started_at": _timestamp(), "instrument": None if hardware else "Simulated WK43100",
              "fixture_trim_verified": False if hardware else None}
    if hardware:
        if not allow_hardware:
            raise ValueError("Hardware acquisition is disabled on this server.")
        if payload.get("direct_connection_confirmed") is not True:
            raise ValueError("Confirm the WK43100 is connected directly to the sample without external bias.")
    if kind == "ac_bias":
        return _create_ac_result(payload, result, before_measure, on_reading)

    level = payload.get("drive_level_v", 1)
    if isinstance(level, bool) or level not in (1, 2):
        raise ValueError("The WK43100 DC drive level must be 1 V or 2 V.")
    if before_measure is not None:
        before_measure()
    if hardware:
        try:
            instrument, readings = _measure_hardware(int(level), count)
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError(f"WK43100 DC resistance acquisition failed: {error}") from error
    else:
        instrument = result["instrument"]
        readings = [_reading(index, f"{1000 + 0.35 * math.sin(index):.6f},")
                    for index in range(1, count + 1)]

    return {
        **result,
        "kind": kind,
        "drive_level_v": int(level),
        "instrument": instrument,
        "completed_at": _timestamp(),
        "readings": readings,
        **_summarize(readings),
        "settings_restored": True if hardware else None,
        "internal_bias_off": True if hardware else None,
    }
