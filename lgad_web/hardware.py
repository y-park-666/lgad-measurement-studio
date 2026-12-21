"""Local bridge to the existing LGAD engine; importing this module never opens hardware.

LGAD_ENGINE_ROOT is the directory containing the sibling lgad_ivcv and swm_ctrl
packages (the lgad_ivcv package directory itself is also accepted). The original
checkout is never changed. All hardware entry points share one process lock.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import fcntl
import importlib
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit, urlunsplit

from .sweep import acquisition_schedule, RateController, SweepStopped
from .transport import TransportSyncError


DEFAULT_ENGINE_ROOT = Path.home() / "LGAD_measurement"
LOCK_DIRECTORY = Path("/tmp")
LCR_SETUP_RECOVERY_POLICY = "generation-scoped-cv-ac-readbacks-v3"


def _engine_root(engine_root=None):
    root = Path(engine_root or os.environ.get("LGAD_ENGINE_ROOT", DEFAULT_ENGINE_ROOT)).expanduser().resolve()
    return root.parent if root.name == "lgad_ivcv" else root


def engine_available(engine_root=None):
    root = _engine_root(engine_root)
    return (root / "lgad_ivcv/ivcv/iv_sw.py").is_file() and (root / "swm_ctrl/websocket_client/__init__.py").is_file()


def _prepare_engine():
    root = _engine_root()
    if not engine_available(root):
        raise RuntimeError("The LGAD measurement engine could not be found. Check LGAD_ENGINE_ROOT.")
    os.environ["MPLBACKEND"] = "Agg"
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))


def hardware_block_reason():
    """Do not compete with the known desktop launchers for the same instruments."""
    for process in Path("/proc").iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            arguments = process.joinpath("cmdline").read_bytes().split(b"\0")
        except (OSError, PermissionError):
            continue
        if not arguments:
            continue
        executable = Path(os.fsdecode(arguments[0])).name
        if not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable):
            continue
        for argument in arguments[1:]:
            name = Path(os.fsdecode(argument)).name
            if name in {"run_gui.py", "iv_measurement_gui.py"}:
                return f"The existing LGAD desktop application is running (PID {process.name}). Close it before using hardware mode."
        if b"-m" in arguments and any(argument in {b"lgad_ivcv.gui", b"lgad_ivcv.gui.app"} for argument in arguments):
            return f"The existing LGAD desktop application is running (PID {process.name})."
    return None


@contextmanager
def _hardware_session():
    reason = hardware_block_reason()
    if reason:
        raise RuntimeError(reason)
    lock_path = LOCK_DIRECTORY / f"lgad-web-hardware-{os.getuid()}.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another LGAD web server is using the physical instruments.") from exc
        _prepare_engine()
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


class _StopLatch:
    """Legacy code may clear its event; an explicit browser Stop stays latched."""
    def __init__(self, event):
        self._event = event

    def set(self):
        self._event.set()

    def clear(self):
        pass

    def is_set(self):
        return self._event.is_set()

    def wait(self, timeout=None):
        return self._event.wait(timeout)


def _strict_lcr_values(raw):
    values = str(raw).strip().split(",")
    if len(values) != 2:
        raise ValueError("The LCR response must contain exactly two values: C and R.")
    result = []
    for token in values:
        value = float(token.strip())
        if not math.isfinite(value) or abs(value) >= 1e30 or value == -1e-30:
            raise ValueError("Invalid LCR measurement response.")
        result.append(value)
    return tuple(result)


def _require_smu_output_off(smu):
    reply = smu.get_output()
    if str(reply).strip().upper() not in {"0", "+0", "OFF"}:
        raise RuntimeError(f"Expected SMU output OFF, received {reply!r}.")


def _require_pau_zero_off(pau):
    output = str(pau.query(":SOUR:VOLT:STAT?")).strip().upper()
    voltage = float(pau.query(":SOUR:VOLT?"))
    if output not in {"0", "+0", "OFF"} or not math.isfinite(voltage) or voltage != 0:
        raise RuntimeError(f"Expected PAU 0 V/output OFF, received {voltage!r} V, {output!r}.")


def _require_lcr_bias_off(lcr, *, emit=None, attempts=3, backoff=(.2, .5)):
    """Confirm OFF with bounded, synchronized recovery of an unreadable reply.

    Never interpret a missing reply as OFF. An ambiguous query must be followed
    by transport resynchronization before another query is sent. A confirmed ON
    reply permits only an idempotent zero/OFF command followed by fresh checks.
    """
    resource = getattr(lcr, "_inst", None)
    address = getattr(resource, "resource_name", None) or getattr(resource, "address", None) or "LCR"
    last = "no response"
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        reply = None
        failure = None
        try:
            reply = str(lcr.query(":MEAS:BIAS-STAT?")).strip()
            fields = [field.strip() for field in reply.split(",")]
            status = int(fields[0]) if len(fields) == 2 else None
            well_formed = status in (0, 1) and math.isfinite(float(fields[1]))
        except Exception as error:
            failure = str(error) or type(error).__name__
            status, well_formed = None, False
        elapsed = time.monotonic() - started
        if emit is not None:
            emit("log", {"message": f"LCR OFF verification {address}: attempt {attempt}/{attempts}, response={reply!r}, elapsed={elapsed:.6f} s" + (f", error={failure}" if failure else ""),
                         "level": "warning" if not well_formed or status != 0 else "info"})
        if well_formed and status == 0:
            if attempt > 1 and emit is not None:
                emit("log", {"message": f"LCR OFF verification recovered for {address} on attempt {attempt}; a fresh OFF response was confirmed.", "level": "warning"})
            return
        last = failure or f"Expected LCR DC bias OFF, received {reply!r}."
        if attempt == attempts:
            break
        if well_formed and status != 0:
            # The reply is complete, so no old query response remains pending.
            lcr.set_dc_voltage(0)
            lcr.set_output("OFF")
        else:
            try:
                from .transport import resynchronize_input
                if resynchronize_input(resource) is not True:
                    raise RuntimeError("The transport did not confirm an empty input queue.")
            except Exception as error:
                raise RuntimeError(f"{last} OFF verification input resynchronization failed: {error}") from error
        time.sleep(backoff[min(attempt - 1, len(backoff) - 1)])
    raise RuntimeError(f"{last} OFF verification remained unconfirmed after {attempts} attempts.")


def _check_lcr_setup_stop(stop_event):
    if stop_event is not None and stop_event.is_set():
        from .cv_acquisition import AcquisitionStopped
        raise AcquisitionStopped()


def _query_lcr_setting(lcr, command, parse, expected, *, label, expected_label=None,
                       emit=None, stop_event=None, attempts=3, backoff=(.2, .5), matches=None):
    """Read a setting with bounded recovery of ambiguous transport responses.

    A complete, valid but wrong setting is a configuration failure, not a
    communication retry. Missing, malformed or failed queries require verified
    identity resynchronization before another query, including shutdown checks.
    Only the initial caller writes the requested setting; retries never silently
    rewrite an unexpected setting or interpret a missing response as success.
    """
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 3:
        raise ValueError("LCR setting verification permits one to three attempts.")
    resource = getattr(lcr, "_inst", None)
    address = getattr(resource, "resource_name", None) or getattr(resource, "address", None) or "LCR"
    expected_label = expected if expected_label is None else expected_label
    matches = (lambda actual, expected: actual == expected) if matches is None else matches
    last = "no response"
    for attempt in range(1, attempts + 1):
        _check_lcr_setup_stop(stop_event)
        started, raw, actual, failure = time.monotonic(), None, None, None
        try:
            raw = lcr.query(command)
            actual = parse(raw)
        except Exception as error:
            failure = str(error) or type(error).__name__
        if emit is not None:
            emit("log", {"level": "info" if failure is None and matches(actual, expected) else "warning",
                         "message": f"LCR setting verification {address}: command={command!r}, attempt {attempt}/{attempts}, response={raw!r}, elapsed={time.monotonic() - started:.6f} s" + (f", error={failure}" if failure else "")})
        if failure is None:
            _check_lcr_setup_stop(stop_event)
            if not matches(actual, expected):
                raise RuntimeError(f"LCR {label} readback {raw!r} does not match {expected_label}.")
            if attempt > 1 and emit is not None:
                emit("log", {"level": "warning", "message": f"LCR setting verification recovered for {address}: {command}, a fresh {expected_label} readback was confirmed on attempt {attempt}."})
            return actual
        last = f"LCR {label} readback {raw!r} does not confirm {expected_label}: {failure}"
        # Even after the last attempt or a Stop, restore a known input boundary
        # before the caller performs the mandatory zero/OFF cleanup queries.
        try:
            from .transport import resynchronize_input
            if resynchronize_input(resource) is not True:
                raise TransportSyncError("The transport did not confirm an empty input queue.")
        except Exception as error:
            raise TransportSyncError(f"{last}; setting verification input resynchronization failed: {error}") from error
        _check_lcr_setup_stop(stop_event)
        if attempt == attempts:
            break
        delay = backoff[min(attempt - 1, len(backoff) - 1)]
        if stop_event is None:
            time.sleep(delay)
        else:
            stop_event.wait(delay)
            _check_lcr_setup_stop(stop_event)
    raise RuntimeError(f"{last}; setting verification remained unconfirmed after {attempts} attempts.")


def _parse_lcr_circuit(raw):
    # Wayne Kerr 4300: PAR=0, SER=1. A pair such as BIAS-STAT's '0,0'
    # belongs to a different command and must not confirm this scalar setting.
    token = str(raw).strip().upper()
    if token in {"0", "+0", "PAR", "PARALLEL", "CPRP"}:
        return "PAR"
    if token in {"1", "+1", "SER", "SERIES", "CSRS"}:
        return "SER"
    raise ValueError("Expected a PAR/SER equivalent-circuit setting.")


def _parse_lcr_speed(raw):
    token = str(raw).strip().upper()
    names = {"0": "MAX", "1": "FAST", "2": "MED", "3": "SLOW"}
    if token in names.values():
        return token
    if token.startswith("+"):
        token = token[1:]
    if token in names:
        return names[token]
    raise ValueError("Expected a MAX/FAST/MED/SLOW LCR speed setting.")


def _parse_lcr_scalar(raw):
    # WK4300 FREQ?/LEV? return one engineering-format number, without units.
    # Reject shifted response pairs, NaN/Inf and arbitrary text as ambiguous.
    token = str(raw).strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", token):
        raise ValueError("Expected one finite numeric LCR setting without units.")
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Expected one finite numeric LCR setting without units.")
    return value


def _invalidate_lcr_ac_conditions(lcr):
    lcr._web_commanded_ac_level = None
    lcr._web_commanded_frequency = None
    lcr._web_verified_ac_conditions = None


def _set_lcr_ac_once(lcr, name, value, setter):
    """Avoid repeating an identical setter; this is not readback verification."""
    requested = value
    value = _parse_lcr_scalar(value)
    if value <= 0:
        raise ValueError("LCR AC level and frequency must be greater than zero.")
    _ensure_lcr_setup_identity(lcr)
    attribute = "_web_commanded_" + name
    commanded = vars(lcr).get(attribute)
    if _same_lcr_generation(commanded, lcr) and len(commanded) == 3 and commanded[2] == value:
        return
    setattr(lcr, attribute, None)
    lcr._web_verified_ac_conditions = None
    result = setter(requested)
    setattr(lcr, attribute, _lcr_generation(lcr) + (value,))
    return result


def _configure_lcr_ac_conditions(lcr, ac_level, frequency, *, emit=None, stop_event=None):
    """Set once per generation and freshly verify both AC conditions per PAD."""
    _check_lcr_setup_stop(stop_event)
    _ensure_lcr_setup_identity(lcr)
    lcr._web_verified_ac_conditions = None
    lcr.set_level(ac_level)
    lcr.set_freq(frequency)
    # A 1e-6 relative tolerance accommodates engineering-format serialization;
    # it is not a hardware-accuracy or setpoint-quantization allowance.
    matches = lambda actual, expected: math.isclose(actual, expected, rel_tol=1e-6, abs_tol=1e-12)
    actual_frequency = _query_lcr_setting(lcr, ":MEAS:FREQ?", _parse_lcr_scalar, float(frequency),
        label="frequency", expected_label=f"{float(frequency):g} Hz", matches=matches,
        emit=emit, stop_event=stop_event)
    actual_level = _query_lcr_setting(lcr, ":MEAS:LEV?", _parse_lcr_scalar, float(ac_level),
        label="AC level", expected_label=f"{float(ac_level):g} V", matches=matches,
        emit=emit, stop_event=stop_event)
    lcr._web_verified_ac_conditions = _lcr_generation(lcr) + (actual_level, actual_frequency)
    return actual_level, actual_frequency


def _pace_lcr_setting(stop_event=None, delay=.1):
    """Allow a changed WK setting to complete before asking for its readback."""
    _check_lcr_setup_stop(stop_event)
    if stop_event is None:
        time.sleep(delay)
    else:
        stop_event.wait(delay)
        _check_lcr_setup_stop(stop_event)


def _lcr_generation(lcr):
    return (getattr(lcr, "_inst", None), vars(lcr).get("_web_configuration_generation", 0))


def _same_lcr_generation(token, lcr):
    current = _lcr_generation(lcr)
    return isinstance(token, tuple) and len(token) >= 2 and token[0] is current[0] and token[1] == current[1]


def _ensure_lcr_setup_identity(lcr):
    from .transport import identity_unverified, resynchronize_input
    if identity_unverified(getattr(lcr, "_inst", None)):
        lcr._web_initialized_generation = None
        lcr._web_verified_speed = None
        lcr._web_commanded_speed = None
        _invalidate_lcr_ac_conditions(lcr)
        if resynchronize_input(lcr._inst) is not True or identity_unverified(lcr._inst):
            raise TransportSyncError("LCR configuration cannot be reused before verified identity resynchronization.")


def _initialize_lcr_once(lcr, *, stop_event=None, emit=None):
    """Initialize once per resource/reinitialization generation, never per PAD."""
    _check_lcr_setup_stop(stop_event)
    _ensure_lcr_setup_identity(lcr)
    if not _same_lcr_generation(vars(lcr).get("_web_initialized_generation"), lcr):
        lcr._web_initialized_generation = None
        lcr._web_verified_speed = None
        lcr.initialize()
        token = _lcr_generation(lcr)
        lcr._web_initialized_generation = token
        # WK4300.initialize explicitly selects PAR and MED. These are commanded
        # defaults only; _prepare_lcr_setup still reads both settings afresh.
        lcr._web_commanded_speed = token + ("MED",)
        if emit is not None:
            emit("log", {"message": "LCR initialized for a new resource generation; subsequent targets retain fresh CpRp/speed/frequency/AC-level verification without repeating identical configuration writes."})


def _configure_lcr_parallel(lcr, *, emit=None, stop_event=None, configure=True):
    """Explicitly configure/read back the QC parallel Cp/Rp equivalent circuit."""
    _check_lcr_setup_stop(stop_event)
    if configure:
        lcr.write(":MEAS:EQU-CCT PAR")
        _pace_lcr_setting(stop_event)
    return _query_lcr_setting(lcr, ":MEAS:EQU-CCT?", _parse_lcr_circuit, "PAR",
                              label="equivalent-circuit", expected_label="CpRp",
                              emit=emit, stop_event=stop_event)


def _configure_lcr_speed(lcr, speed, *, emit=None, stop_event=None, configure=True):
    speed = str(speed).strip().upper()
    if speed not in {"FAST", "MED", "SLOW"}:
        raise ValueError("Select FAST, MED or SLOW LCR speed.")
    _check_lcr_setup_stop(stop_event)
    lcr._web_verified_speed = None
    if configure:
        lcr.write(f":MEAS:SPEED {speed}")
        lcr._web_commanded_speed = _lcr_generation(lcr) + (speed,)
        _pace_lcr_setting(stop_event)
    actual = _query_lcr_setting(lcr, ":MEAS:SPEED?", _parse_lcr_speed, speed,
                               label="speed", emit=emit, stop_event=stop_event)
    lcr._web_verified_speed = _lcr_generation(lcr) + (speed,)
    return actual


def _prepare_lcr_setup(lcr, *, ac_level, frequency, speed, parallel=True,
                       emit=None, stop_event=None):
    """Configure/verify a target with LCR bias OFF; never source ON or trigger.

    Every target gets fresh setting readbacks. Resource generations only avoid
    redundant initialization and identical PAR/speed/AC-condition rewrites.
    This helper can also be exercised in an output-OFF setup-only soak.
    """
    _check_lcr_setup_stop(stop_event)
    _ensure_lcr_setup_identity(lcr)
    lcr.set_dc_voltage(0)
    lcr.set_output("OFF")
    _require_lcr_bias_off(lcr, emit=emit)
    _initialize_lcr_once(lcr, stop_event=stop_event, emit=emit)
    lcr.set_dc_voltage(0)
    _configure_lcr_ac_conditions(lcr, ac_level, frequency, emit=emit, stop_event=stop_event)
    if parallel:
        _configure_lcr_parallel(lcr, emit=emit, stop_event=stop_event, configure=False)
    commanded = vars(lcr).get("_web_commanded_speed")
    already_commanded = _same_lcr_generation(commanded, lcr) and commanded[2] == speed
    _configure_lcr_speed(lcr, speed, emit=emit, stop_event=stop_event, configure=not already_commanded)
    _require_lcr_bias_off(lcr, emit=emit)


def safe_measurement_query(lcr):
    """Do not requery an ambiguous C–V transaction until its input is empty."""
    try:
        raw = lcr.query(":MEAS:TRIG?")
    except Exception as original:
        try:
            from .transport import resynchronize_input
            if resynchronize_input(lcr._inst) is not True:
                raise TransportSyncError("The transport did not confirm an empty input queue.")
        except Exception as recovery:
            raise TransportSyncError(f"LCR measurement query failed and input resynchronization failed: {recovery}") from original
        raise
    if raw is None or not str(raw).strip():
        try:
            from .transport import resynchronize_input
            if resynchronize_input(lcr._inst) is not True:
                raise TransportSyncError("The transport did not confirm an empty input queue.")
        except Exception as recovery:
            raise TransportSyncError(f"LCR measurement reply was blank and input resynchronization failed: {recovery}") from recovery
        raise ValueError("The LCR measurement query returned a blank response; input was resynchronized before retry.")
    # A complete O/R or other nonnumeric instrument response has already been
    # consumed; normal valid-pair retry handles it without draining another reply.
    return raw


def _safe_measurement_classes():
    """Build subclasses lazily: simulation mode needs no scientific/Qt packages."""
    IVMeasurement = importlib.import_module("lgad_ivcv.ivcv.IVMeasurement").IVMeasurement
    CVMeasurement = importlib.import_module("lgad_ivcv.ivcv.CVMeasurement").CVMeasurement
    BaseThread = importlib.import_module("lgad_ivcv.util.thread").BaseThread
    Keithley2470 = importlib.import_module("lgad_ivcv.inst.Keithley2470").Keithley2470
    Keithley6487 = importlib.import_module("lgad_ivcv.inst.Keithley6487").Keithley6487
    WayneKerr4300 = importlib.import_module("lgad_ivcv.inst.WayneKerr4300").WayneKerr4300

    class Safe6487(Keithley6487):
        def initialize(self):
            super().initialize()
            self.current_range = self.min_range

        def initialize_full(self):
            super().initialize_full()
            self.current_range = self.min_range

    class StrictLCR(WayneKerr4300):
        def _check_identity(self, rname):
            from .transport import configure_command_termination
            # WK4300 documents LF and/or EOI. Register before the first IDN so
            # its complete session, including recovery probes, uses LF+EOI.
            configure_command_termination(self._inst, "\n")
            return super()._check_identity(rname)

        def initialize(self):
            self._web_configuration_generation = vars(self).get("_web_configuration_generation", 0) + 1
            self._web_initialized_generation = None
            self._web_verified_speed = None
            self._web_commanded_speed = None
            _invalidate_lcr_ac_conditions(self)
            super().initialize()
            self._web_initialized_generation = _lcr_generation(self)
            self._web_commanded_speed = _lcr_generation(self) + ("MED",)

        def reset(self):
            # InstBase.reset writes the resource directly; route through this
            # wrapper so an explicit reset cannot retain configuration caches.
            return self.write("*RST")

        def write(self, command):
            text = str(command).strip().upper().lstrip(":")
            if text and text.split(None, 1)[0] in {"*RST", "*RCL"}:
                self._web_initialized_generation = None
                self._web_verified_speed = None
                self._web_commanded_speed = None
                _invalidate_lcr_ac_conditions(self)
                self._web_configuration_generation = vars(self).get("_web_configuration_generation", 0) + 1
            elif text.startswith("MEAS:") and not text.startswith(("MEAS:V-BIAS ", "MEAS:BIAS ")):
                self._web_verified_speed = None
                self._web_verified_ac_conditions = None
            result = super().write(command)
            if text.startswith("MEAS:SPEED "):
                try:
                    speed = _parse_lcr_speed(text.split(None, 1)[1])
                except ValueError:
                    self._web_commanded_speed = None
                else:
                    self._web_commanded_speed = _lcr_generation(self) + (speed,)
            for prefix, name in (("MEAS:LEV ", "ac_level"), ("MEAS:FREQ ", "frequency")):
                if text.startswith(prefix):
                    try:
                        value = _parse_lcr_scalar(text.split(None, 1)[1])
                    except ValueError:
                        setattr(self, "_web_commanded_" + name, None)
                    else:
                        setattr(self, "_web_commanded_" + name, _lcr_generation(self) + (value,))
            return result

        def set_level(self, level):
            return _set_lcr_ac_once(self, "ac_level", level, super().set_level)

        def set_freq(self, frequency):
            return _set_lcr_ac_once(self, "frequency", frequency, super().set_freq)

        def measure(self):
            self.sleep()
            return _strict_lcr_values(safe_measurement_query(self))

    class SafeMeasurementMixin:
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.web_shutdown_errors = []
            self.web_export_errors = []

        def _target_context(self):
            config = getattr(self, "web_config", {})
            context = {"target": getattr(self, "web_target", None),
                       "selection_mode": getattr(self, "web_selection_mode", config.get("selection_mode")),
                       "point_count": len(self.measurement_arr), "planned_points": len(self.voltage_array or [])}
            if getattr(self, "web_screening_target", None) is not None:
                context["screening_target"] = self.web_screening_target
            context["acquired_complete"] = context["point_count"] == context["planned_points"] and context["planned_points"] > 0
            return context

        def _make_voltage_array(self, initial_voltage, final_voltage, initial_call=True):
            # The browser preview, simulator and real acquisition share one
            # endpoint-inclusive plan, including a measured return to 0 V.
            from .config import voltage_plan
            config = getattr(self, "web_config", None)
            self.voltage_array = voltage_plan(config or {
                "start_voltage": initial_voltage,
                "end_voltage": final_voltage,
                "voltage_step": self.voltage_step,
                "return_sweep": bool(self.return_sweep and initial_call),
            })
            if config is not None:
                self.web_plan = acquisition_schedule(config)
                self.web_point_metadata = {}
                if config.get("sweep_profile") == "qc":
                    self.web_rate = RateController(self.event)
            self.n_measurement_points = len(self.voltage_array)
            self.n_data_drawn = 0
            self.data_index_to_draw = 0

        def _shutdown_actions(self, actions):
            # Preserve failed commands and readbacks even if a fallback succeeds.
            for description, action in actions:
                try:
                    action()
                except Exception as error:
                    message = f"{description}: {error}"
                    if message not in self.web_shutdown_errors:
                        self.web_shutdown_errors.append(message)

        def _raise_shutdown_errors(self):
            if self.web_shutdown_errors:
                raise RuntimeError("Instrument output shutdown command failed: " + "; ".join(self.web_shutdown_errors))

        def _measure(self):
            self.measurement_in_progress = True
            try:
                for index, voltage in enumerate(self.voltage_array):
                    if self.event.is_set():
                        break
                    self._update_measurement_array(voltage, index)
                if getattr(self, "web_emit", None) is not None:
                    self.web_emit("data_acquired", self._target_context())
            except SweepStopped:
                pass
            finally:
                try:
                    self._ensure_output_off()
                finally:
                    self.measurement_in_progress = False
                    self.return_sweep_started = False
            self._raise_shutdown_errors()
            if getattr(self, "web_emit", None) is not None:
                self.web_emit("target_shutdown_verified", self._target_context())

        def _launch(self):
            def acquire_and_save():
                primary = None
                try:
                    self._measure()
                except BaseException as error:
                    primary = error
                export_error = None
                if self.measurement_arr:
                    try:
                        self.save_results()
                    except BaseException as error:
                        export_error = error
                        self.web_export_errors.append(str(error) or type(error).__name__)
                        if getattr(self, "web_emit", None) is not None:
                            try:
                                self.web_emit("export_error", {**self._target_context(), "error": str(error) or type(error).__name__})
                                self.web_emit("log", {"message": f"Saving acquired target data failed: {error}", "level": "error"})
                            except Exception as diagnostic_error:
                                error.add_note(f"Recording the export failure also failed: {diagnostic_error}")
                if primary is not None:
                    if export_error is not None:
                        primary.add_note(f"Saving acquired data also failed: {export_error}")
                        primary.web_export_errors = list(self.web_export_errors)
                    raise primary
                if export_error is not None:
                    raise RuntimeError(f"Saving acquired data failed: {export_error}") from export_error
            # Save in the target itself: BaseThread's success-only callback used
            # to omit the final target whenever its output verification failed.
            self.measurement_thread = BaseThread(target=acquire_and_save)
            self.measurement_thread.start()

    class SafeIV(SafeMeasurementMixin, IVMeasurement):
        def _update_measurement_array(self, voltage, index, is_forced_return=False, verbose=0):
            config = getattr(self, "web_config", None)
            if config is None:
                return super()._update_measurement_array(voltage, index, is_forced_return, verbose)
            from .single_pad import _pau_values
            entry = self.web_plan[index]
            if self.event.is_set():
                raise SweepStopped()
            if config.get("sweep_profile") == "qc":
                dispatched = self.web_rate.command(voltage, self.smu.set_voltage)
                if self.event.wait(entry["settle_time"]):
                    raise SweepStopped()
            else:
                dispatched = time.monotonic()
                self.smu.set_voltage(voltage)
            read_started = time.monotonic()
            samples = []
            for _ in range(config["iterations"] if config.get("sweep_profile") == "qc" else 1):
                if self.event.is_set():
                    raise SweepStopped()
                voltage_smu, current_smu = (float(value) for value in self.smu.read().split(','))
                current_pau = _pau_values(self.pau.read_autorange())[0] if self.pau is not None else 0.0
                if not all(math.isfinite(value) for value in (voltage_smu, current_smu, current_pau)):
                    raise ValueError("The instrument response contains an invalid value.")
                samples.append((voltage_smu, current_smu, current_pau))
            if self.event.is_set():
                raise SweepStopped()
            voltage_smu, current_smu, current_pau = (sum(row[i] for row in samples)/len(samples) for i in range(3))
            read_completed = time.monotonic()
            self.web_point_metadata = {**entry, "voltage_measured": voltage_smu, "samples": len(samples),
                "voltage_commanded_at": dispatched, "read_started_at": read_started,
                "read_completed_at": read_completed,
                "elapsed_since_command": read_completed - dispatched, "timing_clock": "monotonic_seconds"}
            self.measurement_arr.append([voltage, voltage_smu, current_smu, current_pau])
            point = [voltage, current_pau, current_smu]
            self.output_arr.append(point)
            self.set_status_str(index, is_forced_return)
            self.emit_data_point(point)

        def _initialize_smu(self):
            if not isinstance(self.smu, Keithley2470):
                return super()._initialize_smu()

            smu = self.smu
            smu._ensure_scpi_mode()
            _require_smu_output_off(smu)
            for _ in range(32):
                error = smu.query(":SYST:ERR?").strip()
                if int(error.split(",", 1)[0]) == 0:
                    break
                print(f"Prior Keithley 2470 event: {error}", flush=True)
            else:
                raise RuntimeError("Keithley 2470 error queue did not clear before configuration.")

            smu.write(":SOUR:FUNC VOLT")
            smu.set_voltage(0)
            smu.set_voltage_range(1000)
            smu.write(':SENS:FUNC "CURR"')
            # The 2470 rejects a limit that conflicts with its old fixed range.
            # Selecting the new range after the limit restores fixed ranging.
            smu.write(":SENS:CURR:RANG:AUTO ON")
            smu.set_current_limit(self.current_compliance)
            smu.write(f":SENS:CURR:RANG {self.current_compliance}")
            smu.write(":SENS:CURR:RANG:AUTO OFF")
            smu.write(":SOUR:VOLT:READ:BACK ON")
            error = smu.query(":SYST:ERR?").strip()
            if int(error.split(",", 1)[0]) != 0:
                raise RuntimeError(f"Keithley 2470 configuration failed: {error}")
            autorange = smu.query(":SENS:CURR:RANG:AUTO?").strip()
            measurement_range = float(smu.query(":SENS:CURR:RANG?"))
            if autorange not in {"0", "+0", "OFF"} or not math.isfinite(measurement_range) or measurement_range * 1.05 < self.current_compliance:
                raise RuntimeError(f"Keithley 2470 current range cannot support the requested {self.current_compliance:g} A limit.")

        def _ensure_output_off(self):
            if self.smu is not None:
                rate = getattr(self, "web_rate", None)
                ramp = (("Rate-limited SMU return to 0 V", lambda: rate.move(0, self.smu.set_voltage, shutdown=True)),) if rate else (
                    ("Ramp SMU to 0 V", lambda: self.smu.set_voltage_ramp(0)),
                    ("Set SMU to 0 V", lambda: self.smu.set_voltage(0)),)
                self._shutdown_actions((*ramp,
                    ("Turn SMU output OFF", lambda: self.smu.set_output("off")),
                    ("Verify SMU output OFF", lambda: _require_smu_output_off(self.smu)),
                ))

        def start_measurement(self, reset_event=False):
            try:
                self._make_voltage_array(self.initial_voltage, self.final_voltage)
                if not self.event.is_set():
                    self.smu.configure_voltage_sweep(self.voltage_array)
                    if getattr(self, "web_config", {}).get("sweep_profile") == "qc":
                        self.smu.write(f":SENS:CURR:NPLC {self.web_config['integration_nplc']}")
                        actual_nplc = float(self.smu.query(":SENS:CURR:NPLC?"))
                        if not math.isfinite(actual_nplc) or not math.isclose(actual_nplc, self.web_config["integration_nplc"], rel_tol=1e-4):
                            raise RuntimeError("SMU integration-time readback does not match the requested NPLC.")
                    self.smu.set_current_limit(self.current_compliance)
                    reply = self.smu.get_current_limit()
                    try:
                        current_limit = float(str(reply).strip())
                    except ValueError as error:
                        raise RuntimeError(f"Invalid SMU current compliance readback: {reply!r}.") from error
                    if not math.isfinite(current_limit) or not math.isclose(current_limit, self.current_compliance, rel_tol=1e-4):
                        raise RuntimeError(f"SMU current compliance readback {reply!r} does not match {self.current_compliance:g} A.")
                    if isinstance(self.smu, Keithley2470):
                        error = self.smu.query(":SYST:ERR?").strip()
                        if int(error.split(",", 1)[0]) != 0:
                            raise RuntimeError(f"Keithley 2470 sweep configuration failed: {error}")
                    self.event.wait(0.5)
                if not self.event.is_set():
                    dispatched = time.monotonic()
                    self.smu.set_voltage(0)
                    if getattr(self, "web_rate", None) is not None:
                        self.web_rate.commanded_at = dispatched
                    self.smu.set_output("on")
                    self.event.wait(1)
                self._launch()
            except BaseException:
                self._ensure_output_off()
                raise

    class SafeCV(SafeMeasurementMixin, CVMeasurement):
        def _initialize_lcr(self):
            if getattr(self, "web_config", None) is None:
                return super()._initialize_lcr()
            _initialize_lcr_once(self.lcr, stop_event=self.event, emit=getattr(self, "web_emit", None))
            self.lcr.set_dc_voltage(0)

        def _make_voltage_array(self, initial_voltage, final_voltage, initial_call=True):
            config = getattr(self, "web_config", None)
            if config is None:
                return super()._make_voltage_array(initial_voltage, final_voltage, initial_call)
            from .cv_acquisition import cv_acquisition_plan
            self.web_plan = cv_acquisition_plan(config)
            self.voltage_array = [entry["voltage"] for entry in self.web_plan]
            self.n_measurement_points = len(self.voltage_array)
            self.n_data_drawn = self.data_index_to_draw = 0
            self.web_last_voltage = 0.
            self.web_voltage_changed_at = time.monotonic()
            self.web_point_metadata = {}
            self.web_saved_points = []
            if config.get("sweep_profile") == "qc":
                self.web_rate = RateController(self.event)

        def _check_stop(self):
            from .cv_acquisition import AcquisitionStopped
            if self.event.is_set():
                raise AcquisitionStopped()

        def _wait(self, seconds):
            from .cv_acquisition import AcquisitionStopped
            if self.event.wait(seconds):
                raise AcquisitionStopped()

        def _set_speed(self, speed, *, force_verify=False):
            from .transport import identity_unverified
            if identity_unverified(getattr(self.lcr, "_inst", None)):
                _ensure_lcr_setup_identity(self.lcr)
            verified = vars(self.lcr).get("_web_verified_speed")
            if (not force_verify and _same_lcr_generation(verified, self.lcr) and len(verified) == 3
                    and verified[2] == speed and not identity_unverified(getattr(self.lcr, "_inst", None))):
                return verified[2]
            commanded = vars(self.lcr).get("_web_commanded_speed")
            already_commanded = _same_lcr_generation(commanded, self.lcr) and len(commanded) == 3 and commanded[2] == speed
            _configure_lcr_speed(self.lcr, speed, emit=getattr(self, "web_emit", None),
                                 stop_event=self.event, configure=not already_commanded)

        def _set_bias(self, voltage):
            self._check_stop()
            if voltage == self.web_last_voltage:
                return False
            write = self.pau.set_voltage if self.pau is not None else self.lcr.set_dc_voltage
            if self.web_config.get("sweep_profile") == "qc":
                dispatched_at = self.web_rate.command(voltage, write)
            else:
                dispatched_at = time.monotonic()
                write(voltage)
            self.web_last_voltage = float(voltage)
            # Include communication and the legacy driver's own post-command
            # wait in the trace's "time after bias command" coordinate.
            self.web_voltage_changed_at = dispatched_at
            self._check_stop()
            return True

        def _ramp_bias(self, destination):
            step = abs(self.web_config["voltage_step"])
            while abs(destination - self.web_last_voltage) > step:
                direction = 1 if destination > self.web_last_voltage else -1
                self._set_bias(self.web_last_voltage + direction * step)
            self._set_bias(float(destination))

        def _update_measurement_array(self, voltage, index, is_forced_return=False):
            config = getattr(self, "web_config", None)
            if config is None:
                return super()._update_measurement_array(voltage, index, is_forced_return)
            from .cv_acquisition import read_valid_batch
            from .single_pad import _pau_values
            entry = self.web_plan[index]
            self._check_stop()
            if entry["block_start"]:
                self._set_speed(entry["lcr_speed"], force_verify=config["cv_acquisition"] == "stability")
                if config["cv_acquisition"] == "stability":
                    before_ramp = self.web_voltage_changed_at
                    self._ramp_bias(0.)
                    self._ramp_bias(voltage)
                    if self.web_voltage_changed_at == before_ramp:
                        self.web_voltage_changed_at = time.monotonic()
                self.web_emit("log", {"message": f"C–V {entry['profile']}: {voltage:g} V, {entry['lcr_speed']}, settling {entry['settle_time']:g} s, {entry['samples']} valid readings per point."})
            changed = self._set_bias(voltage)
            if changed or entry["block_start"]:
                self._wait(entry["settle_time"])
            elif entry["hold_interval"]:
                self._wait(entry["hold_interval"])
            read_started = time.monotonic()
            current, voltage_source = (_pau_values(self.pau.read_autorange(), bias=True)
                                       if self.pau is not None else (None, None))
            self._check_stop()
            context = {"target": getattr(self, "web_target", None), "voltage": float(voltage),
                       "voltage_source": voltage_source, "profile": entry["profile"],
                       "sample_index": entry["sample_index"], "hold_index": entry["block_index"], "block_index": entry["block_index"],
                       "lcr_speed": entry["lcr_speed"], "settle_time": entry["settle_time"],
                       "calibration_status": config["cv_calibration_status"],
                       "selection_mode": getattr(self, "web_selection_mode", config["selection_mode"]),
                       **({"screening_target": self.web_screening_target} if getattr(self, "web_screening_target", None) is not None else {}),
                       **{key: entry[key] for key in ("segment", "step", "max_rate") if key in entry},
                       "voltage_commanded_at": self.web_voltage_changed_at,
                       "read_started_at": read_started, "timing_clock": "monotonic_seconds",
                       "voltage_changed_at": self.web_voltage_changed_at}
            result = read_valid_batch(lambda: safe_measurement_query(self.lcr), entry["samples"],
                                      self.event, self.web_emit, context, clock=time.monotonic)
            self._check_stop()
            self.web_point_metadata = {**{k: v for k, v in context.items() if k != "voltage_changed_at"},
                                       **result, "current_pau": current,
                                       "read_completed_at": time.monotonic()}
            self.web_point_metadata["elapsed_since_command"] = self.web_point_metadata["read_completed_at"] - self.web_voltage_changed_at
            self.web_saved_points.append(dict(self.web_point_metadata))
            # Legacy arrays/TXT remain four numeric columns; richer provenance is
            # persisted by the browser's point/raw-reading events.
            point = [float(voltage), result["capacitance"], result["resistance"], current or 0.]
            self.measurement_arr.append(point)
            self.output_arr.append(point)
            self.set_status_str(index, is_forced_return)
            self.emit_data_point(point)

        def save_results(self):
            if getattr(self, "web_config", {}).get("cv_acquisition") != "stability":
                return super().save_results()
            if not self.web_saved_points:
                return
            import csv
            import json
            name = self.get_unique_file_path(self.make_out_file_name(prefix="CV_STABILITY"), extension=".csv")
            with open(name + ".csv", "w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(self.web_saved_points[0]))
                writer.writeheader()
                writer.writerows(self.web_saved_points)
            Path(name + ".json").write_text(json.dumps({"diagnostic": "fixed-bias stability", "config": self.web_config}, indent=2))

        def _measure(self):
            from .cv_acquisition import AcquisitionStopped
            try:
                super()._measure()
            except AcquisitionStopped:
                self._raise_shutdown_errors()

        def _ensure_output_off(self):
            actions = []
            rate = getattr(self, "web_rate", None)
            if self.pau is not None:
                actions.extend((
                    ("Set PAU to 0 V", lambda: rate.move(0, self.pau.set_voltage, shutdown=True) if rate else self.pau.set_voltage(0)),
                    ("Turn PAU output OFF", lambda: self.pau.set_output("OFF")),
                ))
            if self.lcr is not None:
                actions.extend((
                    ("Set LCR bias to 0 V", lambda: rate.move(0, self.lcr.set_dc_voltage, shutdown=True) if rate and self.pau is None else self.lcr.set_dc_voltage(0)),
                    ("Turn LCR bias OFF", lambda: self.lcr.set_output("OFF")),
                ))
            if getattr(self, "web_config", None) is not None:
                if self.pau is not None:
                    actions.append(("Verify PAU 0 V/output OFF", lambda: _require_pau_zero_off(self.pau)))
                if self.lcr is not None:
                    actions.append(("Verify LCR bias OFF", lambda: _require_lcr_bias_off(self.lcr, emit=getattr(self, "web_emit", None))))
            self._shutdown_actions(actions)

        def start_measurement(self):
            from .cv_acquisition import AcquisitionStopped
            try:
                self._make_voltage_array(self.initial_voltage, self.final_voltage)
                if not self.event.is_set():
                    if getattr(self, "web_config", None) is not None:
                        _prepare_lcr_setup(self.lcr, ac_level=self.ac_level, frequency=self.frequency,
                                           speed=self.web_plan[0]["lcr_speed"],
                                           parallel=self.web_config.get("sweep_profile") == "qc",
                                           emit=getattr(self, "web_emit", None), stop_event=self.event)
                    else:
                        self.lcr.set_dc_voltage(0)
                        self.lcr.set_level(self.ac_level)
                        self.lcr.set_freq(self.frequency)
                if not self.event.is_set():
                    if self.pau:
                        dispatched = time.monotonic()
                        self.pau.set_voltage(0)
                        if getattr(self, "web_config", None) is not None:
                            self.web_voltage_changed_at = dispatched
                            if getattr(self, "web_rate", None) is not None:
                                self.web_rate.commanded_at = dispatched
                        if getattr(self, "web_config", None) is not None:
                            _require_pau_zero_off(self.pau)
                            peak = max(abs(v) for v in self.voltage_array)
                            source_range = next(v for v in (10, 50, 500) if peak <= v)
                            self.pau.write(f":SOUR:VOLT:RANG {source_range}")
                            actual_range = float(self.pau.query(":SOUR:VOLT:RANG?"))
                            self.pau.set_current_limit(self.web_current_compliance)
                            actual_limit = float(self.pau.query(":SOUR:VOLT:ILIM?"))
                            if not math.isfinite(actual_range) or not math.isclose(actual_range, source_range, rel_tol=1e-4):
                                raise RuntimeError("PAU voltage range readback does not match the requested range.")
                            if not math.isfinite(actual_limit) or not math.isclose(actual_limit, self.web_current_compliance, rel_tol=1e-4):
                                raise RuntimeError("PAU current compliance readback does not match the requested limit.")
                        else:
                            self.pau.set_current_limit(self.web_current_compliance)
                        if not self.event.is_set():
                            self.pau.set_output("ON")
                    else:
                        if getattr(self, "web_config", None) is not None:
                            self.web_voltage_changed_at = time.monotonic()
                            if getattr(self, "web_rate", None) is not None:
                                self.web_rate.commanded_at = self.web_voltage_changed_at
                        if not self.event.is_set():
                            self.lcr.set_output("ON")
                    self.event.wait(1)
                self._launch()
            except AcquisitionStopped:
                self._ensure_output_off()
                self._raise_shutdown_errors()
            except BaseException:
                self._ensure_output_off()
                raise

    return SafeIV, SafeCV, Safe6487, StrictLCR


def run_measurement(config, stop_event, emit):
    """Run one real acquisition synchronously; Stop only sets a thread-safe flag."""
    from .cv_acquisition import AcquisitionStopped
    if stop_event.is_set():
        return
    with _hardware_session():
        if stop_event.is_set():
            return
        kind = config["kind"]
        if kind == "CV":
            from .transport import TRANSPORT_RECOVERY_POLICY, LCR_COMMAND_TERMINATION_POLICY
            emit("log", {"message": f"LCR setup readback recovery policy: {LCR_SETUP_RECOVERY_POLICY}; transport: {TRANSPORT_RECOVERY_POLICY}; NI LCR command framing: {LCR_COMMAND_TERMINATION_POLICY}. Every target freshly verifies CpRp/speed/frequency/AC level; at most 3 setting attempts require verified identity resynchronization before retry. A confirmed wrong setting fails immediately."})
        from .transport import install_backend_transport
        runner_type = importlib.import_module(
            "lgad_ivcv.ivcv.iv_sw" if kind == "IV" else "lgad_ivcv.ivcv.cv_sw"
        )
        SafeIV, SafeCV, Safe6487, StrictLCR = _safe_measurement_classes()
        # Explicit real resources prevent a long implicit bus scan before a run.
        required_resource = config.get("smu_resource" if kind == "IV" else "lcr_resource")
        if not required_resource:
            raise ValueError("Specify the instrument VISA resource or use Find before hardware acquisition.")
        if config.get("pau_enabled") and not config.get("pau_resource"):
            raise ValueError("A PAU VISA resource is required when PAU is enabled.")
        if kind == "CV" and not config.get("pau_enabled") and min(config["start_voltage"], config["end_voltage"]) < -40:
            raise ValueError("The current measurement engine supports LCR bias down to -40 V.")

        runner = None
        measurement = None
        target = None
        active_selection = config["selection_mode"]
        screening_target = None
        try:
            runner = runner_type.IV_sw(None, False) if kind == "IV" else runner_type.CV_sw(None, False)
            measurement = SafeIV() if kind == "IV" else SafeCV()
            measurement.web_config = config
            measurement.web_emit = emit
            measurement.event = _StopLatch(stop_event)
            runner._stop_requested = _StopLatch(stop_event)
            if kind == "IV":
                runner.iv = measurement
                runner.set_smu(required_resource)
                runner.set_compliance(config["current_compliance"])
                if config.get("pau_enabled"):
                    runner.pau = Safe6487()
                    runner.set_pau(config["pau_resource"])
                else:
                    runner.disable_pau()
                install_backend_transport(runner._get_instrument_backend(), emit)
                runner._ensure_instruments()
                _require_smu_output_off(runner.smu)
                if stop_event.is_set():
                    return
                runner.set_switching_matrix(config["matrix_uri"])
            else:
                runner.cv = measurement
                measurement.web_config = config
                measurement.web_emit = emit
                measurement.web_current_compliance = config["current_compliance"]
                runner.lcr = StrictLCR()
                runner.set_lcr(required_resource)
                runner.set_pau(config.get("pau_resource") if config.get("pau_enabled") else None)
                if not config.get("pau_enabled"):
                    runner.pau = None
                if runner.pau is not None:
                    runner.pau = Safe6487()
                runner.ac_level = config["ac_level"]
                runner.freq = config["frequency"]
                # Establish a known OFF state before any matrix connection or
                # relay command; CV_sw otherwise routes relays before opening
                # instruments in its first target's measure() call.
                def verify_cv_sources_before_routing():
                    # Legacy row/column sessions may close/reopen their backend
                    # between axes. Install the wrapper before any resource opens.
                    install_backend_transport(runner._get_instrument_backend(), emit)
                    runner._ensure_instruments()
                    measurement.lcr, measurement.pau = runner.lcr, runner.pau
                    if runner.pau is not None:
                        reply = str(runner.pau.query(":SOUR:VOLT:STAT?")).strip().upper()
                        if reply not in {"0", "+0", "OFF"}:
                            raise RuntimeError(f"Expected PAU output OFF before relay routing, received {reply!r}.")
                        runner.pau.set_voltage(0)
                        runner.pau.set_output("OFF")
                        _require_pau_zero_off(runner.pau)
                    runner.lcr.set_dc_voltage(0)
                    runner.lcr.set_output("OFF")
                    _require_lcr_bias_off(runner.lcr, emit=emit)
                verify_cv_sources_before_routing()
                if stop_event.is_set():
                    return
                runner.set_switching_matrix(config["matrix_uri"])

            runner.set_basepath(config["result_path"])
            runner.set_sensor_name(config["sensor_name"])
            runner.set_sweep(config["start_voltage"], config["end_voltage"], config["voltage_step"], config["return_sweep"])
            if kind == "CV" and config.get("cv_acquisition") == "stability":
                measurement.set_measurement_time()
                measurement.prepare_output_directory(prefix="CV_STABILITY")
            output = runner.prepare_output_directory("row" if config["selection_mode"] == "screening" else config["selection_mode"])
            emit("result_path", {"path": output})

            def started(next_target, index, total):
                nonlocal target, screening_target
                if kind == "CV":
                    verify_cv_sources_before_routing()
                target = next_target
                measurement.web_target = next_target
                measurement.web_selection_mode = active_selection
                screening_target = (next_target + (16 if active_selection == "column" else 0)
                                    if config["selection_mode"] == "screening" else None)
                measurement.web_screening_target = screening_target
                payload = {"target": next_target, "selection_mode": active_selection,
                           "index": config["targets"].index(screening_target) if screening_target is not None else index,
                           "total": len(config["targets"]) if config["selection_mode"] == "screening" else total}
                if screening_target is not None:
                    payload["screening_target"] = screening_target
                emit("target_started", payload)

            def completed(next_target, index, total):
                if not stop_event.is_set():
                    payload = {"target": next_target, "selection_mode": active_selection,
                               "index": config["targets"].index(screening_target) if screening_target is not None else index,
                               "total": len(config["targets"]) if config["selection_mode"] == "screening" else total}
                    if screening_target is not None:
                        payload["screening_target"] = screening_target
                    emit("target_completed", payload)

            def point(values):
                numeric = [float(value) for value in values]
                if not all(math.isfinite(value) for value in numeric):
                    raise ValueError("The instrument response contains an invalid value.")
                if kind == "IV":
                    voltage, current_pau, current_smu = numeric
                    payload = {"voltage": voltage, "current_pau": current_pau if config.get("pau_enabled") else None, "current_smu": current_smu}
                else:
                    voltage, capacitance, resistance, current_pau = numeric
                    payload = {"voltage": voltage, "capacitance": capacitance, "resistance": resistance, "current_pau": current_pau if config.get("pau_enabled") else None}
                payload.update(getattr(measurement, "web_point_metadata", {}))
                payload.update(target=target, selection_mode=active_selection)
                if screening_target is not None:
                    payload["screening_target"] = screening_target
                emit("point", payload)

            measurement.set_data_callback(point)
            selection = config["selection_mode"]
            emit("log", {"message": "Starting hardware acquisition. A stop request will shut down outputs after the current communication operation."})
            if selection == "screening":
                active_selection = "row"
                rows = [target for target in config["targets"] if target < 16]
                columns = [target - 16 for target in config["targets"] if target >= 16]
                if rows:
                    runner.measure_rows(rows, verbose=0, on_row_start=started, on_row_complete=completed)
                if columns and not stop_event.is_set():
                    active_selection = "column"
                    runner.measure_col(columns, verbose=0, on_col_start=started, on_col_complete=completed)
            elif selection == "channel":
                runner.measure_channel(config["targets"], verbose=0, on_channel_start=started, on_channel_complete=completed)
            elif selection == "row":
                runner.measure_rows(config["targets"], verbose=0, on_row_start=started, on_row_complete=completed)
            else:
                runner.measure_col(config["targets"], verbose=0, on_col_start=started, on_col_complete=completed)
        except AcquisitionStopped:
            if not stop_event.is_set():
                raise
        finally:
            if runner is not None:
                primary_error = sys.exc_info()[1]
                try:
                    if measurement is not None:
                        measurement._ensure_output_off()
                finally:
                    runner.close()
                if measurement is not None and measurement.web_shutdown_errors:
                    message = "Instrument output shutdown command failed: " + "; ".join(measurement.web_shutdown_errors)
                    if primary_error is not None:
                        primary_error.web_shutdown_errors = list(measurement.web_shutdown_errors)
                        if str(primary_error) != message:
                            primary_error.add_note(message)
                        try:
                            emit("shutdown_error", {"errors": list(measurement.web_shutdown_errors), "primary_error": str(primary_error)})
                            emit("log", {"message": message, "level": "error"})
                        except Exception as diagnostic_error:
                            primary_error.add_note(f"Recording the shutdown failure also failed: {diagnostic_error}")
                    else:
                        raise RuntimeError(message)


def discover(instrument, resource=None):
    if instrument not in {"smu", "pau", "lcr"}:
        raise ValueError("Unsupported instrument type.")
    with _hardware_session():
        classes = importlib.import_module("lgad_ivcv.inst")
        backend = importlib.import_module("lgad_ivcv.inst.backend")
        factories = {
            "smu": (classes.Keithley2400, classes.Keithley2470),
            "pau": (classes.Keithley6487,),
            "lcr": (classes.WayneKerr4300,),
        }[instrument]
        if resource:
            for factory in factories:
                driver = factory()
                identity = backend.query_identity(resource, driver._read_termination)
                matches = (driver._verify_msg,) if isinstance(driver._verify_msg, str) else driver._verify_msg
                if any(value in identity for value in matches):
                    return {"resource": resource, "identity": identity.strip(), "status": "connected"}
            raise RuntimeError("The instrument at the specified resource does not match the selected type.")
        for factory in factories:
            driver = factory()
            found = driver.find_inst()
            if found:
                return {"resource": found, "identity": str(driver.found_idn or ""), "status": "connected"}
        raise RuntimeError("No compatible instrument was found.")


def _matrix_monitor_uri(control_uri):
    """Use the gateway's monitor port for gateway-only status commands."""
    parsed = urlsplit(control_uri)
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    userinfo = parsed.netloc.rsplit("@", 1)[0] + "@" if "@" in parsed.netloc else ""
    path = parsed.path.rstrip("/")
    if path in ("", "/control", "/monitor"):
        path = ""
    return urlunsplit(parsed._replace(netloc=f"{userinfo}{host}:8766", path=path, fragment=""))


def matrix_action(action, uri):
    if action not in {"status", "reset"}:
        raise ValueError("Unsupported matrix operation.")
    parsed = urlsplit(uri)
    if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
        raise ValueError("Enter a valid WebSocket address.")
    with _hardware_session():
        WebSocketClientSync = importlib.import_module("swm_ctrl.websocket_client").WebSocketClientSync
        # The gateway assigns roles by port: gateway commands use the monitor
        # port (8766), while Pico commands and explicit reset use control (8765).
        with ExitStack() as connections:
            def connect(address):
                client = WebSocketClientSync(address, timeout=3.0, connect_timeout=3.0)
                connections.callback(client.close)
                client.connect()
                return client

            if action == "reset":
                client = connect(uri)
                reply = client.reset(timeout=15.0)
                if not isinstance(reply, dict) or reply.get("ok") != 1 or reply.get("restarted") != 1:
                    raise RuntimeError(f"Could not verify the Pico restart: {reply}")
            else:
                monitor = connect(_matrix_monitor_uri(uri))
                monitor.gateway_ping()
                client = connect(uri)
                client.ping()
            return {"gateway": {"status": "connected"}, "pico": {"status": "connected"}, "message": "Pico restart verified" if action == "reset" else "Gateway and Pico responses verified"}
