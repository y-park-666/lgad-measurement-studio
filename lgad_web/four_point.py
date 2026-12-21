"""Keithley 2470 4단자(Kelvin) 저항 측정: ±I를 인가하고 SENSE 전압을 읽는다.

Importing this module never opens hardware. Instrument I/O happens only in
`_acquire_hardware`, inside `_hardware_session()` (the interprocess lock shared
with every other hardware entry point of this workspace).

Safety policy (`SAFETY_POLICY`):
* Refuse to start when the 2470 output is already ON; never touch an output
  somebody else enabled.
* Record the original terminal selection and remote-sense settings. With the
  output OFF, select the FRONT terminals (the verified 4-point wiring).
* Always (finally) program 0 A and OUTPUT OFF, and verify OFF. Only after OFF
  is verified, return to 2-wire sensing (voltage and current functions) and to
  the original terminals, then verify that state. The I–V initialization in
  the existing engine keeps whatever terminal/sense state it finds, so leaving
  4-wire sensing enabled would be unsafe for a following I–V sweep.
"""
from __future__ import annotations

import copy
import csv
from contextlib import ExitStack
from datetime import datetime
import importlib
import io
import json
import math
import os
from pathlib import Path
import random
import re
import statistics
from tempfile import NamedTemporaryFile
import threading
import time

from .config import DEFAULTS
from .engine import BusyError
from .hardware import _hardware_session
from .transport import identity_unverified, install_backend_transport, resynchronize_input


FORMAT_VERSION = 2
SAFETY_POLICY = "output-off-front-terminals-restore-2wire-v1"
WIRING = "I1-FORCE HI, I2-FORCE LO, V1-SENSE HI, V2-SENSE LO (front)"
KIND_PREFIXES = {"four_wire": "fourpt", "two_wire_force": "twopt"}
MIN_CURRENT_A = 1e-9
MAX_CURRENT_A = 1e-6
MAX_CURRENTS = 5
OVERFLOW = 9.9e37
NI_USB_VENDOR, NI_USB_PRODUCT = 0x3923, 0x709B
ADAPTER_RESET_WAIT_S = 3.0
GPIB_UNLISTEN, GPIB_GO_TO_LOCAL = 0x3F, 0x01
SIMULATED_INSTRUMENT = "Simulated Keithley 2470"
DEFAULT_SETTINGS = {
    "kind": "four_wire", "currents_a": [100e-9], "v_limit_v": 1.0, "cycles": 3,
    "reads_per_step": 5, "nplc": 1.0, "settle_s": 0.5,
}
LIMITS = {
    "current_a": [MIN_CURRENT_A, MAX_CURRENT_A], "currents": MAX_CURRENTS, "v_limit_v": [0.02, 10.0],
    "cycles": [1, 10], "reads_per_step": [1, 20], "nplc": [0.01, 10.0], "settle_s": [0.1, 5.0],
}
# Warning thresholds (relative values); the page renders the codes in Korean.
SPREAD_WARNING = 0.02
CURRENT_DEPENDENCE_WARNING = 0.05
ZERO_OFFSET_RATIO_WARNING = 10.0
ZERO_DRIFT_WARNING = 0.05
NEAR_LIMIT_FRACTION = 0.9

_RESOURCE = re.compile(r"GPIB0::([1-9]|[12][0-9]|30)::INSTR")
_RUN_ID = re.compile(r"(?!\.)[\w.-]{1,200}")
_STATE_QUERIES = (
    ("terminals", ":ROUT:TERM?"), ("source_function", ":SOUR:FUNC?"), ("sense_function", ":SENS:FUNC?"),
    ("volt_unit", ":SENS:VOLT:UNIT?"), ("volt_rsen", ":SENS:VOLT:RSEN?"), ("curr_rsen", ":SENS:CURR:RSEN?"),
)


class _Stopped(Exception):
    """The browser asked to stop; the remaining steps are skipped."""


def _now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _finite(*values):
    return all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
               for value in values)


def _same_current(a, b):
    return math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-15)


# ---------------------------------------------------------------- validation

def _number(payload, key, low, high, message, *, integer=False):
    value = payload.get(key, DEFAULT_SETTINGS[key])
    if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)):
        raise ValueError(message)
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(message)
    return int(value) if integer else float(value)


def _flag(payload, key, default):
    value = payload.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} 값은 true 또는 false여야 합니다.")
    return value


def normalize_request(payload, *, allow_hardware=False):
    """Validate a browser request before any file or instrument is touched."""
    if not isinstance(payload, dict):
        raise ValueError("JSON 객체가 필요합니다.")
    mode = payload.get("mode", "simulation")
    if mode not in ("simulation", "hardware"):
        raise ValueError("시뮬레이션 또는 실측 모드를 선택하세요.")
    kind = payload.get("kind", DEFAULT_SETTINGS["kind"])
    if kind not in KIND_PREFIXES:
        raise ValueError("측정 방식은 4단자(four_wire) 또는 2단자 비교(two_wire_force)여야 합니다.")
    sample_name = payload.get("sample_name", "")
    if not isinstance(sample_name, str) or len(sample_name) > 100:
        raise ValueError("시료 이름은 100자 이하여야 합니다.")

    currents = payload.get("currents_a", DEFAULT_SETTINGS["currents_a"])
    if not isinstance(currents, list) or not 1 <= len(currents) <= MAX_CURRENTS:
        raise ValueError(f"전류는 1~{MAX_CURRENTS}개를 입력하세요.")
    cleaned = []
    for current in currents:
        if not _finite(current):
            raise ValueError("전류 값이 올바르지 않습니다.")
        # Quantize to the precision sent to the instrument (":SOUR:CURR %.6g").
        current = float(f"{current:.6g}")
        if not MIN_CURRENT_A <= current <= MAX_CURRENT_A:
            raise ValueError("각 전류는 1 nA 이상 1 µA 이하의 양수여야 합니다 (부호는 자동으로 ± 번갈아 인가).")
        if any(_same_current(current, other) for other in cleaned):
            raise ValueError("같은 전류가 두 번 입력되었습니다.")
        cleaned.append(current)
    cleaned.sort()

    resource = payload.get("smu_resource", DEFAULTS["smu_resource"])
    if not isinstance(resource, str) or not _RESOURCE.fullmatch(resource.strip()):
        raise ValueError("SMU 주소는 GPIB0::<1-30>::INSTR 형식이어야 합니다.")

    settings = {
        "mode": mode, "kind": kind, "sample_name": sample_name.strip(), "currents_a": cleaned,
        "v_limit_v": _number(payload, "v_limit_v", *LIMITS["v_limit_v"], "V limit은 0.02~10 V 범위여야 합니다."),
        "cycles": _number(payload, "cycles", *LIMITS["cycles"], "반복 횟수는 1~10 사이의 정수여야 합니다.", integer=True),
        "reads_per_step": _number(payload, "reads_per_step", *LIMITS["reads_per_step"],
                                  "단계당 판독 횟수는 1~20 사이의 정수여야 합니다.", integer=True),
        "nplc": _number(payload, "nplc", *LIMITS["nplc"], "NPLC는 0.01~10 범위여야 합니다."),
        "settle_s": _number(payload, "settle_s", *LIMITS["settle_s"], "안정화 대기는 0.1~5 s 범위여야 합니다."),
        "smu_resource": resource.strip(),
        "reset_adapter_on_timeout": _flag(payload, "reset_adapter_on_timeout", True),
        "return_to_local": _flag(payload, "return_to_local", True),
    }
    if mode == "hardware":
        if not allow_hardware:
            raise ValueError("이 서버에서는 실측이 비활성화되어 있습니다 (--allow-hardware로 시작해야 합니다).")
        if payload.get("wiring_confirmed") is not True:
            raise ValueError("앞판 배선(I1→FORCE HI, I2→FORCE LO, V1→SENSE HI, V2→SENSE LO)을 확인했다고 표시하세요.")
    return settings


def step_plan(settings):
    """(set current, phase, cycle) in acquisition order: 0 A, (+I, −I) × cycles per current, 0 A."""
    plan = [(0.0, "zero_start", None)]
    for current in settings["currents_a"]:
        for cycle in range(settings["cycles"]):
            plan += [(current, "pair", cycle), (-current, "pair", cycle)]
    plan.append((0.0, "zero_end", None))
    return plan


# ---------------------------------------------------------------- analysis

def make_step(set_a, phase, cycle, readings, tripped):
    rows = []
    for voltage, current in readings:
        rows.append({"v": voltage if _finite(voltage) else None, "i": current if _finite(current) else None})
    valid = [row for row in rows if _finite(row["v"], row["i"]) and abs(row["v"]) < OVERFLOW
             and abs(row["i"]) < OVERFLOW]
    step = {"set_a": set_a, "phase": phase, "readings": rows, "v_limit_tripped": bool(tripped),
            "v_mean": statistics.fmean(row["v"] for row in valid) if valid else None,
            "i_mean": statistics.fmean(row["i"] for row in valid) if valid else None,
            "timestamp": _now()}
    if cycle is not None:
        step["cycle"] = cycle
    if len(valid) != len(rows):
        step["invalid_readings"] = len(rows) - len(valid)
    return step


def summarize_steps(steps, currents):
    """R = (V₊ − V₋)/(I₊ − I₋) per (+I, −I) pair, using the source readback current."""
    results = []
    for current in currents:
        positive = [s for s in steps if s.get("phase", "pair") == "pair" and _same_current(s["set_a"], current)]
        negative = [s for s in steps if s.get("phase", "pair") == "pair" and _same_current(s["set_a"], -current)]
        pairs, used = [], []
        for plus, minus in zip(positive, negative):
            if (_finite(plus.get("v_mean"), minus.get("v_mean"), plus.get("i_mean"), minus.get("i_mean"))
                    and plus["i_mean"] != minus["i_mean"]):
                pairs.append((plus["v_mean"] - minus["v_mean"]) / (plus["i_mean"] - minus["i_mean"]))
                used.append((plus, minus))
        if not pairs:
            continue
        resistance = statistics.fmean(pairs)
        v_plus = statistics.fmean(plus["v_mean"] for plus, _ in used)
        v_minus = statistics.fmean(minus["v_mean"] for _, minus in used)
        results.append({
            "current_a": current, "r_ohm": resistance, "r_pairs_ohm": pairs,
            "spread": (max(pairs) - min(pairs)) / abs(resistance) if resistance else None,
            "r_std_ohm": statistics.stdev(pairs) if len(pairs) > 1 else None,
            "v_plus": v_plus, "v_minus": v_minus,
            "i_plus": statistics.fmean(plus["i_mean"] for plus, _ in used),
            "i_minus": statistics.fmean(minus["i_mean"] for _, minus in used),
            "offset_v": (v_plus + v_minus) / 2,
            "v_limit_tripped": any(step.get("v_limit_tripped") for step in positive + negative),
        })
    zero = [step["v_mean"] for step in steps if step.get("set_a") == 0 and _finite(step.get("v_mean"))]
    return results, zero


def assess(record):
    """Warning codes for a stored or live record (older files included)."""
    warnings = []
    results = [r for r in record.get("results") or [] if isinstance(r, dict)]
    limit = record.get("v_limit_v")
    for result in results:
        current = result.get("current_a")
        if result.get("v_limit_tripped"):
            warnings.append({"code": "v_limit_tripped", "current_a": current})
        elif _finite(limit, result.get("v_plus"), result.get("v_minus")) and limit > 0 and \
                max(abs(result["v_plus"]), abs(result["v_minus"])) > NEAR_LIMIT_FRACTION * limit:
            warnings.append({"code": "near_limit", "current_a": current})
        if _finite(result.get("r_ohm")) and result["r_ohm"] <= 0:
            warnings.append({"code": "nonpositive_resistance", "current_a": current})
        if _finite(result.get("spread")) and result["spread"] > SPREAD_WARNING:
            warnings.append({"code": "spread_high", "current_a": current, "spread": result["spread"]})
    signals = [abs(r["v_plus"] - r["v_minus"]) / 2 for r in results if _finite(r.get("v_plus"), r.get("v_minus"))]
    signal = min(signals) if signals else None
    zero = [value for value in record.get("zero_current_v") or [] if _finite(value)]
    if zero and signal:
        largest = max(abs(value) for value in zero)
        if largest > ZERO_OFFSET_RATIO_WARNING * signal:
            warnings.append({"code": "zero_offset_large", "v": largest, "ratio": largest / signal})
    if len(zero) >= 2 and signal and abs(zero[-1] - zero[0]) > ZERO_DRIFT_WARNING * 2 * signal:
        warnings.append({"code": "zero_drift", "drift_v": zero[-1] - zero[0]})
    values = [r["r_ohm"] for r in results if _finite(r.get("r_ohm"))]
    if len(values) >= 2 and statistics.fmean(values):
        relative = (max(values) - min(values)) / abs(statistics.fmean(values))
        if relative > CURRENT_DEPENDENCE_WARNING:
            warnings.append({"code": "current_dependence", "relative": relative})
    invalid = sum(step.get("invalid_readings", 0) for step in record.get("steps") or [] if isinstance(step, dict))
    if invalid:
        warnings.append({"code": "invalid_readings", "count": invalid})
    return warnings


def _refresh_summary(record):
    record["results"], record["zero_current_v"] = summarize_steps(record["steps"], record["currents_a"])
    record["warnings"] = assess(record)


def new_record(settings):
    hardware = settings["mode"] == "hardware"
    return {
        "format_version": FORMAT_VERSION, "id": None, "kind": settings["kind"], "mode": settings["mode"],
        "status": "running", "error": None, "sample_name": settings["sample_name"] or "unlabeled",
        "instrument": None if hardware else SIMULATED_INSTRUMENT, "smu_resource": settings["smu_resource"],
        "started_at": _now(), "completed_at": None, "wiring": WIRING,
        "v_limit_v": settings["v_limit_v"], "nplc": settings["nplc"], "reads_per_step": settings["reads_per_step"],
        "cycles": settings["cycles"], "settle_s": settings["settle_s"], "currents_a": list(settings["currents_a"]),
        "safety_policy": SAFETY_POLICY, "output_after": None, "instrument_before": None,
        "instrument_after": None, "settings_restored": None, "adapter_usb_reset": False,
        "front_panel_local": None, "zero_current_v": [], "results": [], "steps": [], "warnings": [],
        "progress": {"completed_steps": 0, "total_steps": len(step_plan(settings)), "current": None},
        "log": [],
    }


# ---------------------------------------------------------------- acquisition

class _RunContext:
    """Thread-safe access to one live record."""

    def __init__(self, record, lock, stop_event, save=None):
        self.record = record
        self.lock = lock
        self.stop_event = stop_event
        self._save = save

    def set(self, **fields):
        with self.lock:
            self.record.update(fields)

    def log(self, level, message):
        item = {"time": _now(), "level": level, "message": str(message)[:4000]}
        with self.lock:
            self.record["log"] = (self.record["log"] + [item])[-300:]

    def begin_step(self, set_a, phase, cycle, index):
        with self.lock:
            self.record["progress"]["current"] = {"set_a": set_a, "phase": phase, "cycle": cycle, "index": index}

    def add_step(self, step):
        with self.lock:
            self.record["steps"].append(step)
            self.record["progress"]["completed_steps"] = len(self.record["steps"])
            _refresh_summary(self.record)
            snapshot = copy.deepcopy(self.record)
        if self._save is not None:
            self._save(snapshot)

    def wait(self, seconds):
        """Sleep, waking early on Stop. Returns True when stopped."""
        return self.stop_event.wait(seconds)


def _run_sequence(driver, ctx, settings, settle_s):
    for index, (set_a, phase, cycle) in enumerate(step_plan(settings)):
        if ctx.stop_event.is_set():
            raise _Stopped()
        ctx.begin_step(set_a, phase, cycle, index)
        driver.set_current(set_a)
        if ctx.wait(settle_s):
            raise _Stopped()
        readings = [driver.read() for _ in range(settings["reads_per_step"])]
        ctx.add_step(make_step(set_a, phase, cycle, readings, driver.limit_tripped()))


class _SimulatedSMU:
    """Synthetic bar: 12.73 kΩ, ~95 kΩ per probe contact (2-wire), ~0.94 mV offset, slow drift."""

    def __init__(self, settings, rng):
        self.rng = rng
        self.four_wire = settings["kind"] == "four_wire"
        self.limit = settings["v_limit_v"]
        self.resistance = 12_730.0 if self.four_wire else 12_730.0 + 2 * 95_000.0
        self.current = 0.0
        self.changes = 0
        self.tripped = False

    def set_current(self, amps):
        self.current = amps
        self.changes += 1
        self.tripped = False

    def read(self):
        current = self.current * (1 - 3e-5) + self.rng.gauss(0, 7e-13)
        voltage = 0.94e-3 - 1.5e-6 * self.changes + current * self.resistance + self.rng.gauss(0, 8e-6)
        if abs(voltage) > self.limit:
            voltage, self.tripped = math.copysign(self.limit, voltage), True
        return voltage, current

    def limit_tripped(self):
        return self.tripped


def _acquire_simulation(ctx, settings, *, step_delay=0.12, rng=None):
    _run_sequence(_SimulatedSMU(settings, rng or random.Random()), ctx, settings, step_delay)


class _Keithley2470:
    def __init__(self, resource):
        self.resource = resource

    def query(self, command):
        reply = str(self.resource.query(command)).strip()
        if not reply:
            raise RuntimeError(f"2470이 {command}에 빈 응답을 보냈습니다.")
        return reply

    def write(self, command):
        self.resource.write(command)

    def error(self):
        reply = self.query(":SYST:ERR?")
        try:
            return int(reply.split(",", 1)[0]), reply
        except ValueError as error:
            raise RuntimeError(f"2470 오류 큐 응답을 해석할 수 없습니다: {reply!r}") from error

    def require_no_error(self, where):
        code, reply = self.error()
        if code:
            raise RuntimeError(f"{where} 후 2470 오류: {reply}")

    def set_current(self, amps):
        self.write(f":SOUR:CURR {amps:.6g}")

    def read(self):
        reply = self.query(':READ? "defbuffer1", READ, SOUR')
        parts = reply.split(",")
        try:
            if len(parts) != 2:
                raise ValueError(reply)
            return float(parts[0]), float(parts[1])
        except ValueError as error:
            raise RuntimeError(f"2470 측정 응답(전압, 전류)을 해석할 수 없습니다: {reply!r}") from error

    def resynchronize(self):
        """Existing verified transport recovery (adapter completion + cached *IDN? match); read-only."""
        try:
            return resynchronize_input(self.resource) is True
        except Exception:
            return False

    def limit_tripped(self):
        reply = self.query(":SOUR:CURR:VLIM:TRIP?")
        if reply not in ("0", "1"):
            raise RuntimeError(f"2470 V limit 상태 응답이 올바르지 않습니다: {reply!r}")
        return reply == "1"


def _usb_timeout(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if getattr(error, "errno", None) == 110 or type(error).__name__ == "USBTimeoutError":
            return True
        error = error.__cause__ or error.__context__
    return False


def _reset_adapter():
    """USB-reset the NI GPIB-USB-HS. Only used before any GPIB byte reached an instrument."""
    usb_core = importlib.import_module("usb.core")
    usb_util = importlib.import_module("usb.util")
    device = usb_core.find(idVendor=NI_USB_VENDOR, idProduct=NI_USB_PRODUCT)
    if device is None:
        raise RuntimeError("USB 재설정할 NI GPIB-USB-HS(3923:709b)를 찾지 못했습니다.")
    try:
        device.reset()
    finally:
        usb_util.dispose_resources(device)
    time.sleep(ADAPTER_RESET_WAIT_S)


def _open_smu(stack, backend_module, settings, ctx):
    def emit(event, payload):
        if event == "log" and isinstance(payload, dict):
            ctx.log(payload.get("level", "info"), payload.get("message", ""))

    attempts = 2 if settings["reset_adapter_on_timeout"] else 1
    for attempt in range(1, attempts + 1):
        backend = backend_module.InstrumentBackend()
        try:
            install_backend_transport(backend, emit)
            # Opening constructs the adapter controller (ready handshake and
            # TNT4882 register initialization); no instrument is addressed yet.
            resource = backend.open_resource(settings["smu_resource"])
        except Exception as error:
            try:
                backend.close()
            except Exception:
                pass
            if attempt < attempts and _usb_timeout(error):
                ctx.log("warning", f"GPIB 어댑터가 초기화 중 응답하지 않았습니다 ({error}). "
                                   f"USB 재설정 후 {ADAPTER_RESET_WAIT_S:g} s 기다렸다가 한 번 다시 엽니다.")
                ctx.set(adapter_usb_reset=True)
                _reset_adapter()
                continue
            if _usb_timeout(error):
                raise RuntimeError(f"GPIB 어댑터(NI GPIB-USB-HS)가 응답하지 않습니다: {error}. "
                                   "다른 측정 프로그램이 쓰고 있지 않은지 확인하고, USB를 다시 꽂은 뒤 시도하세요.") from error
            raise
        stack.callback(backend.close)
        return resource
    raise AssertionError("unreachable")


def _drain_prior_errors(smu, ctx):
    for _ in range(32):
        code, reply = smu.error()
        if code == 0:
            return
        ctx.log("info", f"측정 전 2470 오류 큐에 남아 있던 항목: {reply}")
    smu.write("*CLS")


def _configure(smu, settings):
    four_wire = settings["kind"] == "four_wire"
    limit, nplc = settings["v_limit_v"], settings["nplc"]
    for command in (":SOUR:FUNC CURR", ":SOUR:CURR 0", f":SOUR:CURR:VLIM {limit:.6g}", ":SOUR:CURR:RANG:AUTO ON",
                    ":SOUR:CURR:READ:BACK ON", ':SENS:FUNC "VOLT"',
                    # A front-panel "Measure Resistance" selection switches the
                    # unit to OHM; READ? would then return V/I, not volts.
                    ":SENS:VOLT:UNIT VOLT", f":SENS:VOLT:RSEN {'ON' if four_wire else 'OFF'}",
                    ":SENS:VOLT:RANG:AUTO ON", f":SENS:VOLT:NPLC {nplc:.6g}"):
        smu.write(command)
    smu.require_no_error("측정 설정")
    checks = (
        (":SOUR:FUNC?", lambda reply: reply.upper().startswith("CURR")),
        (":SENS:FUNC?", lambda reply: reply.strip('"').upper().startswith("VOLT")),
        (":SOUR:CURR?", lambda reply: float(reply) == 0),
        (":SOUR:CURR:VLIM?", lambda reply: math.isclose(float(reply), limit, rel_tol=1e-6)),
        (":SENS:VOLT:UNIT?", lambda reply: reply.upper() == "VOLT"),
        (":SENS:VOLT:RSEN?", lambda reply: reply == ("1" if four_wire else "0")),
        (":SENS:VOLT:NPLC?", lambda reply: math.isclose(float(reply), nplc, rel_tol=1e-3)),
        (":ROUT:TERM?", lambda reply: reply.upper() == "FRON"),
        (":OUTP?", lambda reply: reply == "0"),
    )
    readback = {}
    for command, accept in checks:
        reply = readback[command] = smu.query(command)
        try:
            accepted = accept(reply)
        except ValueError:
            accepted = False
        if not accepted:
            raise RuntimeError(f"2470 설정 확인 실패: {command} → {reply!r}")
    smu.require_no_error("설정 확인")
    return readback


def _with_recovery(smu, action):
    """Run an idempotent shutdown command; after a transport error retry once following verified resync."""
    try:
        return action()
    except Exception:
        if not smu.resynchronize():
            raise
        return action()


def _shutdown_and_restore(smu, ctx, before):
    problems = []
    if identity_unverified(smu.resource) and not smu.resynchronize():
        problems.append("GPIB 응답 동기화를 확인하지 못했습니다")
    for label, command in (("0 A", ":SOUR:CURR 0"), ("OUTPUT OFF", ":OUTP OFF")):
        try:
            _with_recovery(smu, lambda command=command: smu.write(command))
        except Exception as error:
            problems.append(f"{label}: {error}")
    output = None
    for attempt in range(3):
        try:
            output = _with_recovery(smu, lambda: smu.query(":OUTP?"))
            if output == "0":
                break
            smu.write(":OUTP OFF")
        except Exception as error:
            problems.append(f":OUTP?: {error}")
        time.sleep(0.2)
    ctx.set(output_after=output)
    if output != "0":
        ctx.set(settings_restored=False)
        raise RuntimeError("2470 OUTPUT OFF를 확인하지 못했습니다. 앞판에서 OUTPUT이 꺼졌는지 직접 확인하세요. "
                           + "; ".join(problems))

    # Sensing and terminals change only while the output is verified OFF.
    target = before["terminals"].upper()
    for command in (":SENS:VOLT:RSEN OFF", ":SENS:CURR:RSEN OFF"):
        try:
            smu.write(command)
        except Exception as error:
            problems.append(f"{command}: {error}")
    try:
        if smu.query(":ROUT:TERM?").upper() != target:
            smu.write(f":ROUT:TERM {target}")
    except Exception as error:
        problems.append(f":ROUT:TERM {target}: {error}")
    after = {}
    for key, command in (("terminals", ":ROUT:TERM?"), ("volt_rsen", ":SENS:VOLT:RSEN?"),
                         ("curr_rsen", ":SENS:CURR:RSEN?"), ("output", ":OUTP?")):
        try:
            after[key] = smu.query(command)
        except Exception as error:
            after[key] = None
            problems.append(f"{command}: {error}")
    try:
        smu.require_no_error("2-wire·단자 복귀")
    except Exception as error:
        problems.append(str(error))
    restored = ((after["terminals"] or "").upper() == target and after["volt_rsen"] == "0"
                and after["curr_rsen"] == "0" and after["output"] == "0" and not problems)
    ctx.set(instrument_after=after, settings_restored=restored)
    if not restored:
        raise RuntimeError("출력은 OFF이지만 2-wire/원래 단자 복귀를 확인하지 못했습니다. I–V 측정 전에 앞판에서 "
                           f"Sense=2-Wire, 단자={target}인지 확인하세요. ({'; '.join(problems) or after})")
    ctx.log("info", f"OUTPUT OFF 확인 · 2-wire(RSEN OFF) · {target} 단자로 복귀했습니다.")


def _measure_on_smu(smu, ctx, settings):
    identity = smu.query("*IDN?")
    ctx.set(instrument=identity)
    if "MODEL 2470" not in identity.upper():
        raise RuntimeError(f"{settings['smu_resource']}에서 Keithley 2470이 아닌 기기가 응답했습니다: {identity!r}")
    if smu.query("*LANG?").upper() != "SCPI":
        raise RuntimeError("2470 명령 언어가 SCPI가 아닙니다. 앞판에서 SCPI로 바꾸고 재부팅하세요.")
    _drain_prior_errors(smu, ctx)
    output = smu.query(":OUTP?")
    if output != "0":
        raise RuntimeError(f"2470 OUTPUT이 켜져 있습니다({output!r}). 앞판에서 OUTPUT을 끈 뒤 다시 측정하세요. "
                           "이 페이지는 다른 사람이 켠 출력을 건드리지 않습니다.")
    before = {key: smu.query(command) for key, command in _STATE_QUERIES}
    ctx.set(instrument_before=before)
    smu.require_no_error("초기 상태 조회")
    if before["terminals"].upper() not in ("FRON", "REAR"):
        raise RuntimeError(f"2470 단자 상태를 알 수 없습니다: {before['terminals']!r}")
    ctx.log("info", "초기 상태: " + ", ".join(f"{key}={value}" for key, value in before.items()))

    primary = None
    try:
        smu.write("*CLS")
        if before["terminals"].upper() != "FRON":
            smu.write(":ROUT:TERM FRON")
            ctx.log("info", f"출력 OFF 상태에서 단자를 {before['terminals']} → FRONT로 바꿨습니다 (측정 후 복귀).")
        ctx.set(configuration_readback=_configure(smu, settings))
        smu.write(":OUTP ON")
        if smu.query(":OUTP?") != "1":
            raise RuntimeError("2470 OUTPUT ON이 확인되지 않았습니다.")
        ctx.log("info", "OUTPUT ON · 0 A에서 시작합니다.")
        _run_sequence(smu, ctx, settings, settings["settle_s"])
        smu.require_no_error("측정")
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            _shutdown_and_restore(smu, ctx, before)
        except Exception as cleanup:
            if primary is None:
                raise
            ctx.set(cleanup_error=str(cleanup))
            ctx.log("error", f"정리 단계 실패: {cleanup}")


def _go_to_local(resource):
    """Best-effort GPIB Go To Local (UNL, listen address, GTL); unverified on this adapter."""
    try:
        address = resource.address
        resource.controller.command(bytes([GPIB_UNLISTEN, 0x20 + address, GPIB_GO_TO_LOCAL]))
    except Exception as error:
        return f"failed: {error}"
    return "sent"


def _acquire_hardware(ctx, settings):
    with _hardware_session():
        backend_module = importlib.import_module("lgad_ivcv.inst.backend")
        with ExitStack() as stack:
            resource = _open_smu(stack, backend_module, settings, ctx)
            try:
                _measure_on_smu(_Keithley2470(resource), ctx, settings)
            finally:
                if settings["return_to_local"]:
                    state = _go_to_local(resource)
                    ctx.set(front_panel_local=state)
                    ctx.log("info" if state == "sent" else "warning", f"앞판 LOCAL 복귀(GTL): {state}")
                else:
                    ctx.set(front_panel_local="skipped")


# ---------------------------------------------------------------- storage

def _safe_name(text):
    name = re.sub(r"[^\w-]", "_", text.strip())[:60].strip("_")
    return name or "unlabeled"


def _spreadsheet_text(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def _write_atomic(path, text):
    temporary = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
                                delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _dump(record):
    return json.dumps(record, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


class FourPointStore:
    """JSON files in one folder, compatible with the first command-line runs."""

    def __init__(self, directory):
        self.directory = Path(directory).resolve()

    def create(self, record):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        prefix = KIND_PREFIXES[record["kind"]]
        if record["mode"] == "simulation":
            prefix = "sim-" + prefix
        base = f"{prefix}-{stamp}-{_safe_name(record['sample_name'])}"
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            for number in range(1, 100):
                stem = base if number == 1 else f"{base}-{number}"
                path = self.directory / f"{stem}.json"
                try:
                    with path.open("x", encoding="utf-8") as stream:
                        record["id"] = stem
                        stream.write(_dump(record))
                except FileExistsError:
                    continue
                return path
        except OSError as error:
            raise ValueError(f"결과를 {self.directory}에 저장할 수 없습니다: {error}") from error
        raise ValueError("같은 이름의 결과 파일이 너무 많습니다.")

    def save(self, record):
        _write_atomic(self.directory / f"{record['id']}.json", _dump(record))

    def path(self, run_id):
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise FileNotFoundError("Result not found.")
        path = self.directory / f"{run_id}.json"
        if path.parent != self.directory or not path.is_file():
            raise FileNotFoundError("Result not found.")
        return path

    def load(self, run_id):
        path = self.path(run_id)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise FileNotFoundError("Result not readable.") from error
        if not isinstance(record, dict):
            raise FileNotFoundError("Result not readable.")
        return _normalize_loaded(record, run_id)

    def records(self):
        if not self.directory.is_dir():
            return []
        loaded = []
        for path in self.directory.glob("*.json"):
            if path.name.startswith(".") or not _RUN_ID.fullmatch(path.stem):
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(record, dict) and isinstance(record.get("steps", []), list):
                loaded.append(_normalize_loaded(record, path.stem))
        return sorted(loaded, key=lambda item: str(item.get("started_at") or ""), reverse=True)


def _normalize_loaded(record, run_id):
    """Defaults for the first command-line files; stored results are never recomputed."""
    record = dict(record)
    legacy = "format_version" not in record
    record.update(id=run_id, legacy=legacy)
    record.setdefault("mode", "hardware")
    record.setdefault("status", "completed")
    record.setdefault("error", None)
    record.setdefault("steps", [])
    record.setdefault("results", [])
    if not isinstance(record.get("currents_a"), list):
        record["currents_a"] = [r.get("current_a") for r in record["results"] if isinstance(r, dict)]
    if legacy or not isinstance(record.get("warnings"), list):
        record["warnings"] = assess(record)
    return record


def run_summary(record):
    return {
        key: record.get(key) for key in (
            "id", "kind", "mode", "status", "error", "sample_name", "started_at", "completed_at", "note",
            "legacy", "v_limit_v", "nplc", "cycles", "reads_per_step", "settings_restored", "output_after")
    } | {
        "results": [{key: r.get(key) for key in ("current_a", "r_ohm", "spread", "v_limit_tripped")}
                    for r in record.get("results") or [] if isinstance(r, dict)],
        "warning_codes": sorted({w.get("code") for w in record.get("warnings") or [] if isinstance(w, dict)}),
    }


_READING_FIELDS = (
    "run_id", "sample_name", "kind", "mode", "status", "started_at", "step_index", "phase", "cycle",
    "set_current_a", "reading_index", "voltage_v", "source_current_a", "step_v_mean", "step_i_mean",
    "v_limit_tripped", "step_timestamp", "note",
)
_SUMMARY_FIELDS = (
    "run_id", "started_at", "completed_at", "sample_name", "kind", "mode", "status", "current_a", "r_ohm",
    "r_pairs_ohm", "spread", "r_std_ohm", "v_plus", "v_minus", "i_plus", "i_minus", "offset_v",
    "zero_v_start", "zero_v_end", "v_limit_tripped", "v_limit_v", "nplc", "cycles", "reads_per_step",
    "settings_restored", "warnings", "instrument", "note", "error",
)


def readings_csv(record):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, _READING_FIELDS)
    writer.writeheader()
    common = {"run_id": record.get("id"), "sample_name": _spreadsheet_text(record.get("sample_name")),
              "kind": record.get("kind"), "mode": record.get("mode"), "status": record.get("status"),
              "started_at": record.get("started_at"), "note": _spreadsheet_text(record.get("note"))}
    for step_index, step in enumerate(record.get("steps") or []):
        phase = step.get("phase") or ("zero" if step.get("set_a") == 0 else "pair")
        for reading_index, reading in enumerate(step.get("readings") or [], 1):
            writer.writerow({**common, "step_index": step_index, "phase": phase, "cycle": step.get("cycle"),
                             "set_current_a": step.get("set_a"), "reading_index": reading_index,
                             "voltage_v": reading.get("v"), "source_current_a": reading.get("i"),
                             "step_v_mean": step.get("v_mean"), "step_i_mean": step.get("i_mean"),
                             "v_limit_tripped": step.get("v_limit_tripped"),
                             "step_timestamp": step.get("timestamp")})
    return stream.getvalue()


def summary_csv(records):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, _SUMMARY_FIELDS)
    writer.writeheader()
    for record in records:
        zero = record.get("zero_current_v") or []
        common = {key: record.get(key) for key in _SUMMARY_FIELDS if key in record}
        common.update(run_id=record.get("id"), sample_name=_spreadsheet_text(record.get("sample_name")),
                      note=_spreadsheet_text(record.get("note")), error=_spreadsheet_text(record.get("error")),
                      zero_v_start=zero[0] if zero else None, zero_v_end=zero[-1] if len(zero) > 1 else None,
                      warnings=";".join(sorted({w.get("code") for w in record.get("warnings") or []
                                                if isinstance(w, dict) and w.get("code")})))
        results = [r for r in record.get("results") or [] if isinstance(r, dict)] or [{}]
        for result in results:
            row = dict(common)
            row.update({key: result.get(key) for key in _SUMMARY_FIELDS if key in result})
            pairs = result.get("r_pairs_ohm")
            row["r_pairs_ohm"] = ";".join(repr(value) for value in pairs) if isinstance(pairs, list) else None
            writer.writerow({key: row.get(key) for key in _SUMMARY_FIELDS})
    return stream.getvalue()


# ---------------------------------------------------------------- service

class FourPointService:
    """One 4-point run at a time; hardware runs also hold the workspace busy flag."""

    def __init__(self, manager, directory=None, *, simulation_step_delay=0.12):
        self.manager = manager
        self.store = FourPointStore(directory or Path(manager.data_dir).parent / "four_point")
        self.simulation_step_delay = simulation_step_delay
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._run = None
        self._thread = None

    @property
    def directory(self):
        return self.store.directory

    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def status(self, *, analysis_only=False):
        with self.manager.lock:
            try:
                self.manager._check_ready("hardware")
            except (RuntimeError, ValueError) as error:
                reason = str(error)
            else:
                reason = None
        if analysis_only:
            reason = "분석 전용 서버입니다. 측정 작업 공간(8768)에서 측정하세요."
        return {
            "hardware_enabled": self.manager.hardware_enabled and not analysis_only,
            "hardware_allowed": reason is None, "hardware_block_reason": reason,
            "simulation_allowed": not analysis_only, "smu_resource": DEFAULTS["smu_resource"],
            "result_directory": str(self.directory), "defaults": DEFAULT_SETTINGS, "limits": LIMITS,
            "wiring": WIRING, "safety_policy": SAFETY_POLICY, **self.live(),
        }

    def live(self):
        with self._lock:
            return {"busy": self.running(), "run": copy.deepcopy(self._run)}

    def start(self, payload):
        settings = normalize_request(payload, allow_hardware=self.manager.hardware_enabled)
        hardware = settings["mode"] == "hardware"
        with self._lock:
            if self.running():
                raise BusyError("4단자 측정이 이미 진행 중입니다.")
            if hardware:
                with self.manager.lock:
                    self.manager._check_ready("hardware")
                    self.manager._state.update(busy=True, operation="four_point")
            try:
                record = new_record(settings)
                self.store.create(record)
                self._run = record
                self._stop.clear()
                worker = threading.Thread(target=self._work, args=(record, settings),
                                          name="lgad-four-point", daemon=False)
                worker.start()
                self._thread = worker
                if hardware:
                    self.manager.thread = worker
            except BaseException:
                if hardware:
                    self._release_manager()
                raise
        return self.live()

    def stop(self):
        with self._lock:
            if self.running():
                self._stop.set()
                if self._run is not None:
                    self._run["stop_requested"] = True
        return self.live()

    def _release_manager(self):
        with self.manager.lock:
            if self.manager._state.get("operation") == "four_point":
                self.manager._state.update(busy=False, operation=None)

    def _save(self, snapshot):
        try:
            self.store.save(snapshot)
        except OSError as error:
            with self._lock:
                self._run["save_error"] = str(error)

    def _work(self, record, settings):
        ctx = _RunContext(record, self._lock, self._stop, self._save)
        hardware = settings["mode"] == "hardware"
        status, error = "completed", None
        try:
            ctx.log("info", ("실측" if hardware else "시뮬레이션") + " 시작: "
                    + ", ".join(f"±{current * 1e9:g} nA" for current in settings["currents_a"])
                    + f", {settings['cycles']}쌍, V limit {settings['v_limit_v']:g} V, NPLC {settings['nplc']:g}")
            if hardware:
                _acquire_hardware(ctx, settings)
            else:
                _acquire_simulation(ctx, settings, step_delay=self.simulation_step_delay)
        except _Stopped:
            status = "stopped"
            ctx.log("warning", "중지 요청으로 남은 단계를 건너뛰었습니다.")
        except Exception as exc:
            status, error = "failed", str(exc) or type(exc).__name__
            ctx.log("error", error)
        finally:
            with self._lock:
                cleanup = record.get("cleanup_error")
                if cleanup:
                    status = "failed"
                    error = f"{error} / 정리 실패: {cleanup}" if error else f"정리 실패: {cleanup}"
                record.update(status=status, error=error, completed_at=_now())
                record["progress"]["current"] = None
                _refresh_summary(record)
                snapshot = copy.deepcopy(record)
            self._save(snapshot)
            if hardware:
                self._release_manager()

    def list_runs(self):
        return [run_summary(record) for record in self.store.records()]

    def load_run(self, run_id):
        with self._lock:
            if self._run is not None and self._run.get("id") == run_id:
                return copy.deepcopy(self._run)
        return self.store.load(run_id)


def api_get(service, path, *, analysis_only=False):
    """Dispatch GET /api/four-point/...; returns (body, csv_filename or None)."""
    tail = path.removeprefix("/api/four-point/")
    if tail == "status":
        return service.status(analysis_only=analysis_only), None
    if tail == "run":
        return service.live(), None
    if tail == "runs":
        return {"runs": service.list_runs(), "directory": str(service.directory)}, None
    if tail == "runs.csv":
        return summary_csv(service.store.records()), "four-point-summary.csv"
    parts = tail.split("/")
    if len(parts) == 2 and parts[0] == "runs":
        return service.load_run(parts[1]), None
    if len(parts) == 3 and parts[0] == "runs" and parts[2] == "csv":
        record = service.load_run(parts[1])
        return readings_csv(record), re.sub(r"[^A-Za-z0-9_.-]", "_", parts[1]) + ".csv"
    raise FileNotFoundError("Not found.")
