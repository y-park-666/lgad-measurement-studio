"""Pure planning and valid-reading aggregation shared by Matrix C–V paths."""
from datetime import datetime
import math
import statistics
import time

from .transport import TransportSyncError


class AcquisitionStopped(Exception):
    """A partial batch was canceled; its raw readings remain available."""


def cv_acquisition_plan(config, sweep_voltages=None):
    """Return summary-point settings; repeated holds do not rewrite the bias."""
    if config.get("cv_acquisition", "sweep") != "stability":
        from .sweep import acquisition_schedule
        schedule = acquisition_schedule(config) if sweep_voltages is None else [
            {"voltage": v, "segment": "manual", "step": config["voltage_step"],
             "settle_time": config.get("settle_time", .5), "max_rate": None} for v in sweep_voltages]
        return [{**entry, "profile": "sweep",
                 "lcr_speed": config.get("lcr_speed", "MED"), "samples": config.get("iterations", 1),
                 "sample_index": i + 1, "block_index": 0, "block_start": i == 0,
                 "hold_interval": 0.0} for i, entry in enumerate(schedule)]
    holds = config.get("cv_hold_voltages", [-40., -50., -60.])
    readings = config.get("cv_hold_readings", 30)
    average = config.get("cv_average_samples", 10)
    if (not isinstance(holds, list) or not 1 <= len(holds) <= 20 or
            any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not -500 <= v <= 0 for v in holds)):
        raise ValueError("Enter between 1 and 20 finite hold voltages from -500 to 0 V.")
    if isinstance(readings, bool) or not isinstance(readings, int) or not 2 <= readings <= 1000:
        raise ValueError("Hold readings must be an integer from 2 to 1000.")
    if isinstance(average, bool) or not isinstance(average, int) or not 2 <= average <= 100:
        raise ValueError("Comparison averaging must be an integer from 2 to 100.")
    if len(holds) * readings * 4 > 20000 or len(holds) * readings * (3 + average) > 1000000:
        raise ValueError("Fixed-bias comparison exceeds the acquisition point/read limit.")
    profiles = (("baseline", "MED", 0., 1), ("slow", "SLOW", 0., 1),
                ("settled", "MED", .5, 1),
                ("averaged", "MED", 0., config.get("cv_average_samples", 10)))
    plan = []
    block = 0
    for voltage in holds:
        for profile, speed, settle, samples in profiles:
            for i in range(readings):
                plan.append({"voltage": float(voltage), "profile": profile, "settle_time": settle,
                             "lcr_speed": speed, "samples": samples, "sample_index": i + 1,
                             "block_index": block, "block_start": i == 0,
                             "hold_interval": config.get("cv_hold_interval", .1)})
            block += 1
    return plan


def valid_lcr_pair(raw):
    fields = str(raw).strip().split(",") if isinstance(raw, str) else list(raw)
    if len(fields) != 2:
        raise ValueError("The LCR response must contain exactly two values: C and R.")
    values = tuple(float(v) for v in fields)
    if any(not math.isfinite(v) or abs(v) >= 1e30 or v == -1e-30 for v in values):
        raise ValueError("Invalid or overload LCR measurement response.")
    return values


def read_valid_batch(read, samples, stop_event, emit, context, *, clock=time.monotonic,
                     max_attempts=10):
    """Average exactly N valid signed pairs; failed attempts never count as samples.

    Standard deviations are sample standard deviations (ddof=1); a single
    reading has no estimable dispersion and therefore reports None.
    """
    accepted = []
    for sample in range(1, samples + 1):
        for attempt in range(1, max_attempts + 1):
            if stop_event.is_set():
                raise AcquisitionStopped()
            raw = None
            error = None
            pair = None
            read_started = clock()
            try:
                raw = read()
                pair = valid_lcr_pair(raw)
            except TransportSyncError:
                raise
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            now = clock()
            record = {**context, "time": datetime.now().astimezone().isoformat(timespec="microseconds"),
                      "read_started_at": read_started, "read_completed_at": now,
                      "elapsed_since_command": max(0., now - context["voltage_changed_at"]),
                      "timing_clock": "monotonic_seconds",
                      "elapsed_time": max(0., now - context["voltage_changed_at"]),
                      "valid": pair is not None, "raw_response": str(raw) if raw is not None else None,
                      "reading_index": sample, "attempt_index": attempt,
                      "capacitance": pair[0] if pair else None,
                      "resistance": pair[1] if pair else None, "error": error}
            record.pop("voltage_changed_at", None)
            emit("cv_reading", record)
            if stop_event.is_set():
                raise AcquisitionStopped()
            if pair is not None:
                accepted.append(pair)
                break
            if attempt == max_attempts:
                raise RuntimeError(f"LCR valid reading {sample}/{samples} failed after {max_attempts} attempts: {error}")
            if stop_event.wait(.1):
                raise AcquisitionStopped()
    c, r = zip(*accepted)
    return {"capacitance": statistics.fmean(c), "resistance": statistics.fmean(r),
            "samples": len(accepted), "capacitance_std": statistics.stdev(c) if len(c) > 1 else None,
            "resistance_std": statistics.stdev(r) if len(r) > 1 else None,
            "elapsed_time": max(0., clock() - context["voltage_changed_at"])}
