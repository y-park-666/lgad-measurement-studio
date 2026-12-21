"""Hardware-independent QC acquisition plans and command-dispatch rate control.

The PDF's settling times are implemented as waits after the voltage command
returns. The rate limit constrains command dispatches; it is not a measurement
of the instrument's physical voltage slew.
"""
from decimal import Decimal, ROUND_CEILING
import math
import time


QC_REFERENCE = {
    "source": "QC_setups_Specifications.pdf",
    "date": "05/02/2026 (as printed)",
    "pages": {"IV": [10], "CV": [18]},
    "notes": [
        "PDF settling time is implemented as a post-command wait; acquisition and communication add time.",
        "The 5 V/s cap constrains command dispatches, not verified physical voltage slew.",
        "The explicit 5 V/s cap for C-V approaches/returns is an engineering choice; the PDF's explicit rate statement is for I-V.",
        "This profile does not certify QC acceptance, wiring, compliance, or validation of the selected frequency for a sensor.",
        "Nominal Ugl/Ufd/UBD are supplied by the operator; none is inferred from a partially measured sweep.",
        "Manual Matrix I-V preserves its immediate legacy read and has no added post-command settling wait.",
        "Overlapping I-V fine regions use 2 V steps throughout the overlap; a negative C-V coarse boundary is clipped to 0 V.",
    ],
}


class SweepStopped(Exception):
    """A rate-limit wait was interrupted before a voltage command."""


def _positive(config, key):
    raw = config.get(key)
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{key}: Enter the positive nominal voltage magnitude for the QC profile.")
    try:
        value = float(raw)
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError(f"{key}: Enter a finite positive voltage magnitude.") from error
    if not math.isfinite(value) or not 0 < value <= 1000:
        raise ValueError(f"{key}: Enter a finite positive voltage magnitude no greater than 1000 V.")
    return Decimal(str(value))


def _append_segment(plan, start, end, step, settle, name):
    """Append exact endpoints once, including nonintegral boundaries."""
    start, end, step = (Decimal(str(v)) for v in (start, end, step))
    if start == end:
        values = [start]
    else:
        count = int((abs(end - start) / step).to_integral_value(rounding=ROUND_CEILING))
        if count + len(plan) > 20_000:
            raise ValueError("A target may contain at most 20,000 measurement points.")
        direction = 1 if end > start else -1
        values = [start + direction * step * i for i in range(count)] + [end]
    for value in values:
        voltage = -float(value) if value else 0.0
        if plan and plan[-1]["voltage"] == voltage:
            continue
        plan.append({"voltage": voltage, "segment": name, "step": float(step),
                     "settle_time": float(settle), "max_rate": 5.0})


def acquisition_schedule(config):
    """Return the point grid and per-point timing for manual or PDF QC sweeps.

    Shared boundaries are measured once. A boundary belongs to the segment
    arriving there, so its recorded step/settling time describes that segment.
    An optional measured return reverses the same exact voltage grid.
    """
    if config.get("cv_acquisition") == "stability":
        if config.get("sweep_profile") == "qc":
            raise ValueError("The QC sweep profile cannot be combined with fixed-bias stability comparison.")
        from .cv_acquisition import cv_acquisition_plan
        return [dict(entry, segment=entry["profile"], step=float(config.get("voltage_step", 1)), max_rate=None)
                for entry in cv_acquisition_plan(config)]
    if config.get("sweep_profile", "manual") != "qc":
        from .config import voltage_plan
        points = voltage_plan(config)
        settle = (0.0 if config.get("measurement_system", "matrix") == "matrix" and
                  config.get("kind", "IV") == "IV" else float(config.get("settle_time", .5)))
        return [{"voltage": voltage, "segment": "manual", "step": float(config["voltage_step"]),
                 "settle_time": settle, "max_rate": None}
                for voltage in points]
    ufd = _positive(config, "qc_ufd")
    plan = []
    if config.get("kind", "IV") == "IV":
        ubd = _positive(config, "qc_ubd")
        if ufd >= ubd:
            raise ValueError("Nominal Ufd must be below nominal UBD for an I-V QC sweep.")
        low_end = min(ufd + 5, ubd)
        high_start = max(Decimal(0), ubd - 30)
        if low_end >= high_start:
            # No coarse gap remains: both fine regions form one fine grid.
            _append_segment(plan, 0, low_end, 2, .5, "iv_low")
            _append_segment(plan, low_end, ubd, 2, .5, "iv_breakdown")
        else:
            _append_segment(plan, 0, low_end, 2, .5, "iv_low")
            _append_segment(plan, low_end, high_start, 10, 2, "iv_middle")
            _append_segment(plan, high_start, ubd, 2, .5, "iv_breakdown")
    else:
        ugl = _positive(config, "qc_ugl")
        if ugl > ufd:
            raise ValueError("Nominal Ugl must not exceed nominal Ufd for a C-V QC sweep.")
        end = ufd + 10
        if end > 500:
            raise ValueError("The C-V QC endpoint Ufd + 10 V must not exceed the 500 V bias range.")
        coarse_end = max(Decimal(0), ugl - 10)
        if coarse_end:
            _append_segment(plan, 0, coarse_end, 5, 2, "cv_coarse")
        _append_segment(plan, coarse_end, end, .2, .5, "cv_fine")
    if config.get("return_sweep", False):
        plan.extend(dict(entry, segment=entry["segment"] + "_return") for entry in reversed(plan[:-1]))
    if len(plan) > 20_000:
        raise ValueError("A target may contain at most 20,000 measurement points.")
    return plan


class RateController:
    """Pace voltage command dispatches using a monotonic clock.

    ``move`` also limits unmeasured approaches and shutdown returns to steps of
    at most 2 V. A latched Stop cancels normal waits; shutdown uses an independent
    sleeper so that requesting Stop cannot skip the controlled return to zero.
    The voltage/time state is updated immediately before a write, conservatively
    retaining the attempted destination if the write subsequently fails.
    """
    def __init__(self, stop_event, *, voltage=0.0, max_rate=5.0, clock=None, sleeper=None):
        self.stop_event = stop_event
        self.clock = clock or time.monotonic
        self.sleeper = sleeper or time.sleep
        self.max_rate = float(max_rate)
        self.voltage = float(voltage)
        self.commanded_at = self.clock()

    def command(self, destination, write, *, shutdown=False):
        destination = float(destination)
        if not shutdown and self.stop_event.is_set():
            raise SweepStopped()
        delay = abs(destination - self.voltage) / self.max_rate - (self.clock() - self.commanded_at)
        while delay > 1e-9:
            if shutdown:
                self.sleeper(min(delay, .1))
            elif self.stop_event.wait(delay):
                raise SweepStopped()
            delay = abs(destination - self.voltage) / self.max_rate - (self.clock() - self.commanded_at)
        if not shutdown and self.stop_event.is_set():
            raise SweepStopped()
        self.commanded_at = self.clock()
        self.voltage = destination
        write(destination)
        return self.commanded_at

    def move(self, destination, write, *, shutdown=False):
        destination = float(destination)
        while abs(destination - self.voltage) > 2.0:
            direction = 1 if destination > self.voltage else -1
            self.command(self.voltage + 2.0 * direction, write, shutdown=shutdown)
        return self.command(destination, write, shutdown=shutdown)
