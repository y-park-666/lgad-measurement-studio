"""QC scheduling and acquisition timing use fake clocks and fake drivers only."""
from contextlib import nullcontext
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lgad_web.config import DEFAULTS, normalize_config, voltage_plan
from lgad_web.cv_acquisition import cv_acquisition_plan
from lgad_web.sweep import acquisition_schedule, RateController, SweepStopped
from lgad_web import hardware, single_pad


class Clock:
    def __init__(self):
        self.value = 0.0

    def now(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class Event:
    def __init__(self, clock):
        self.clock = clock
        self.stopped = False
        self.waits = []

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, seconds):
        self.waits.append(seconds)
        if not self.stopped:
            self.clock.advance(seconds)
        return self.stopped


class QCPlanTests(unittest.TestCase):
    def test_qc_is_default_and_never_guesses_missing_sensor_nominals(self):
        self.assertEqual(DEFAULTS["sweep_profile"], "qc")
        self.assertEqual(DEFAULTS["frequency"], 10000)
        self.assertEqual(DEFAULTS["lcr_model"], "CpRp")
        self.assertEqual(DEFAULTS["ac_level"], .1)
        for key in ("qc_ugl", "qc_ufd", "qc_ubd"):
            self.assertIsNone(DEFAULTS[key])
        for system in ("matrix", "single_pad"):
            for kind in ("IV", "CV"):
                with self.subTest(system=system, kind=kind):
                    settings = {"measurement_system": system, "kind": kind}
                    with self.assertRaisesRegex(ValueError, "qc_ufd"):
                        normalize_config(settings)
                    settings.update(qc_ufd=70)
                    with self.assertRaisesRegex(ValueError, "qc_ubd" if kind == "IV" else "qc_ugl"):
                        normalize_config(settings)
                    settings.update(qc_ubd=180) if kind == "IV" else settings.update(qc_ugl=45)
                    config = normalize_config(settings)
                    self.assertEqual(config["sweep_profile"], "qc")
                    self.assertEqual(config["frequency"], 10000)
                    self.assertEqual(config["end_voltage"], -180 if kind == "IV" else -80)

    def iv(self, **updates):
        return normalize_config(dict(sweep_profile="qc", qc_ufd=60, qc_ubd=180, **updates))

    def cv(self, **updates):
        return normalize_config(dict(kind="CV", sweep_profile="qc", qc_ugl=45, qc_ufd=70,
                                     frequency=10000, **updates))

    def test_iv_segments_exact_boundaries_shared_plan_and_return(self):
        config = self.iv(return_sweep=True)
        schedule = acquisition_schedule(config)
        self.assertEqual([p["voltage"] for p in schedule], voltage_plan(config))
        outward = schedule[:58]
        self.assertEqual(len(schedule), 115)
        self.assertEqual(outward[-1]["voltage"], -180)
        self.assertEqual(outward[33], dict(voltage=-65., segment="iv_low", step=2., settle_time=.5, max_rate=5.))
        self.assertEqual(outward[34], dict(voltage=-75., segment="iv_middle", step=10., settle_time=2., max_rate=5.))
        self.assertEqual(outward[42]["voltage"], -150)
        self.assertEqual(outward[43]["segment"], "iv_breakdown")
        self.assertEqual([p["voltage"] for p in schedule[58:]], [p["voltage"] for p in reversed(outward[:-1])])
        self.assertEqual(schedule[-1]["voltage"], 0)
        self.assertTrue(schedule[-1]["segment"].endswith("_return"))
        self.assertEqual((config["start_voltage"], config["end_voltage"]), (0, -180))

    def test_cv_uses_5v_then_point2v_and_per_segment_waits(self):
        config = self.cv()
        schedule = acquisition_schedule(config)
        self.assertEqual(len(schedule), 233)
        self.assertEqual([p["voltage"] for p in schedule[:8]], [0, -5, -10, -15, -20, -25, -30, -35])
        self.assertEqual(schedule[8], dict(voltage=-35.2, segment="cv_fine", step=.2, settle_time=.5, max_rate=5.))
        self.assertEqual(schedule[-1]["voltage"], -80)
        self.assertEqual(cv_acquisition_plan(config)[7]["settle_time"], 2)
        self.assertEqual(cv_acquisition_plan(config)[8]["settle_time"], .5)
        self.assertEqual([p["voltage"] for p in cv_acquisition_plan(config)], voltage_plan(config))

    def test_overlapping_iv_regions_remain_fine_and_cv_negative_boundary_is_clipped(self):
        config = normalize_config(dict(sweep_profile="qc", qc_ufd=60, qc_ubd=80))
        schedule = acquisition_schedule(config)
        self.assertNotIn("iv_middle", {p["segment"] for p in schedule})
        self.assertTrue(all(abs(a["voltage"]-b["voltage"]) <= 2 for a, b in zip(schedule, schedule[1:])))
        cv = normalize_config(dict(kind="CV", sweep_profile="qc", qc_ugl=5, qc_ufd=20, frequency=10000))
        self.assertEqual({p["segment"] for p in acquisition_schedule(cv)}, {"cv_fine"})
        self.assertEqual(voltage_plan(cv)[-1], -30)

    def test_no_nominal_defaults_and_only_kind_relevant_nominals_required(self):
        self.assertIsNone(DEFAULTS["qc_ugl"])
        self.assertIsNone(self.iv()["qc_ugl"])
        self.assertIsNone(self.cv()["qc_ubd"])
        invalid = [dict(sweep_profile="qc"), dict(sweep_profile="qc", qc_ufd=60),
                   dict(sweep_profile="qc", qc_ufd=180, qc_ubd=60),
                   dict(sweep_profile="qc", qc_ufd=60, qc_ubd=float("nan")),
                   dict(kind="CV", sweep_profile="qc", qc_ufd=70, frequency=10000),
                   dict(kind="CV", sweep_profile="qc", qc_ugl=80, qc_ufd=70, frequency=10000)]
        for data in invalid:
            with self.subTest(data=data), self.assertRaises(ValueError):
                normalize_config(data)

    def test_cv_qc_rejects_wrong_frequency_large_ac_and_stability(self):
        for update in ({"frequency": 1000}, {"ac_level": .6}, {"ac_level": 1.},
                       {"cv_acquisition": "stability"}, {"lcr_model": "CsRs"}):
            data = dict(kind="CV", sweep_profile="qc", qc_ugl=45, qc_ufd=70, frequency=10000)
            data.update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                normalize_config(data)

    def test_manual_matrix_iv_keeps_no_added_wait_single_and_cv_keep_configured_wait(self):
        matrix = normalize_config(dict(sweep_profile="manual", start_voltage=0, end_voltage=-2, voltage_step=1, settle_time=.7))
        self.assertEqual([p["voltage"] for p in acquisition_schedule(matrix)], [0, -1, -2])
        self.assertEqual({p["settle_time"] for p in acquisition_schedule(matrix)}, {0})
        self.assertEqual({p["max_rate"] for p in acquisition_schedule(matrix)}, {None})
        for updates in ({"kind": "CV"}, {"measurement_system": "single_pad"}):
            config = normalize_config(dict(sweep_profile="manual", end_voltage=-2, settle_time=.7, **updates))
            self.assertEqual({p["settle_time"] for p in acquisition_schedule(config)}, {.7})

    def test_screening_requires_all32_and_explicit_iv_current_assignment(self):
        base = dict(sweep_profile="manual", selection_mode="screening", targets=list(range(32)), screening_current_channel="pau")
        self.assertEqual(normalize_config(base)["targets"], list(range(32)))
        for update in ({"targets": list(range(16))}, {"screening_current_channel": "unassigned"},
                       {"pau_enabled": False}):
            data = dict(base)
            data.update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                normalize_config(data)

    def test_stability_schedule_keeps_actual_profile_waits_and_sample_counts(self):
        config = normalize_config(dict(sweep_profile="manual", kind="CV", cv_acquisition="stability", cv_hold_voltages=[-40],
                                       cv_hold_readings=2, cv_average_samples=5, settle_time=7))
        schedule = acquisition_schedule(config)
        self.assertEqual([p["segment"] for p in schedule], [s for s in ("baseline", "slow", "settled", "averaged") for _ in range(2)])
        self.assertEqual([p["settle_time"] for p in schedule], [0, 0, 0, 0, .5, .5, 0, 0])
        self.assertEqual([p["samples"] for p in schedule], [1]*6 + [5]*2)


class RateTests(unittest.TestCase):
    def test_command_rate_uses_elapsed_read_time_and_shutdown_survives_stop(self):
        clock = Clock()
        event = Event(clock)
        rate = RateController(event, clock=clock.now, sleeper=clock.advance)
        writes = []
        write = lambda v: writes.append((clock.now(), v))
        rate.command(0, write)
        rate.command(-2, write)
        clock.advance(.5)  # Previous dwell/read time counts toward the cap.
        rate.command(-12, write)
        event.set()
        with self.assertRaises(SweepStopped):
            rate.command(-14, write)
        rate.move(0, write, shutdown=True)
        self.assertEqual(writes[-1][1], 0)
        for (ta, va), (tb, vb) in zip(writes, writes[1:]):
            self.assertGreaterEqual(tb-ta+1e-8, abs(vb-va)/5)
        self.assertTrue(all(abs(a[1]-b[1]) <= 2 for a, b in zip(writes[2:], writes[3:])))
        self.assertAlmostEqual(writes[2][0], 2.4)

    def test_stop_inside_rate_wait_cancels_before_write(self):
        clock = Clock()
        event = Event(clock)
        rate = RateController(event, clock=clock.now, sleeper=clock.advance)
        def stop_wait(seconds):
            event.set()
            return True
        event.wait = stop_wait
        write = Mock()
        with self.assertRaises(SweepStopped):
            rate.command(-10, write)
        write.assert_not_called()
        self.assertEqual(rate.voltage, 0)


@unittest.skipUnless(hardware.engine_available(), "existing engine checkout is not installed")
class QCAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hardware._prepare_engine()
        cls.SafeIV, cls.SafeCV, _, _ = hardware._safe_measurement_classes()

    def test_matrix_iv_qc_waits_and_emits_measured_voltage_then_rate_returns_on_stop(self):
        config = normalize_config(dict(sweep_profile="qc", qc_ufd=1, qc_ubd=8, pau_enabled=False))
        clock = Clock()
        event = Event(clock)
        m = self.SafeIV()
        m.web_config = config
        m.event = event
        m.smu = Mock()
        m.smu.get_output.return_value = "0"
        m.smu.read.return_value = "-1.99,-1e-9"
        m.pau = None
        m._make_voltage_array(0, -8)
        m.web_rate = RateController(event, clock=clock.now, sleeper=clock.advance)
        writes = []
        m.smu.set_voltage.side_effect = lambda v: writes.append((clock.now(), v))
        points = []
        m.set_data_callback(points.append)
        with patch.object(hardware.time, "monotonic", side_effect=clock.now):
            m._update_measurement_array(-2, 1)
            event.set()
            m._ensure_output_off()
        self.assertEqual(list(points[0]), [-2, 0, -1e-9])
        meta = m.web_point_metadata
        self.assertEqual(meta["voltage_measured"], -1.99)
        self.assertEqual(meta["segment"], "iv_low")
        self.assertAlmostEqual(meta["read_started_at"]-meta["voltage_commanded_at"], .5)
        self.assertEqual(meta["timing_clock"], "monotonic_seconds")
        self.assertEqual(writes[-1][1], 0)
        self.assertGreaterEqual(writes[-1][0]-writes[-2][0], .4)
        m.smu.set_voltage_ramp.assert_not_called()
        m.smu.set_output.assert_called_once_with("off")

    def test_matrix_cv_qc_uses_segment_settle_and_raw_timing(self):
        config = normalize_config(dict(kind="CV", sweep_profile="qc", qc_ugl=15, qc_ufd=20, frequency=10000))
        clock = Clock()
        event = Event(clock)
        m = self.SafeCV()
        m.web_config = config
        m.event = event
        m.web_emit = Mock()
        m.web_target = 0
        m.lcr = Mock()
        m.lcr.query.return_value = "1e-12,1e9"
        m.pau = Mock()
        m.pau.read_autorange.return_value = "1e-9A,0,-5"
        m._make_voltage_array(0, -30)
        m.web_rate = RateController(event, clock=clock.now, sleeper=clock.advance)
        with patch.object(hardware.time, "monotonic", side_effect=clock.now):
            m._update_measurement_array(-5, 1)
        meta = m.web_point_metadata
        self.assertEqual(meta["segment"], "cv_coarse")
        self.assertAlmostEqual(meta["read_started_at"]-meta["voltage_commanded_at"], 2.)
        raw = m.web_emit.call_args_list[-1].args[1]
        self.assertEqual(raw["timing_clock"], "monotonic_seconds")
        self.assertIn("read_completed_at", raw)
        self.assertEqual(raw["segment"], "cv_coarse")
        self.assertEqual(raw["read_started_at"], meta["read_started_at"])

    def test_matrix_iv_qc_averages_exact_samples_and_discards_partial_stopped_batch(self):
        config = normalize_config(dict(sweep_profile="qc", qc_ufd=1, qc_ubd=8, pau_enabled=False, iterations=3))
        clock = Clock()
        event = Event(clock)
        m = self.SafeIV()
        m.web_config = config
        m.event = event
        m.smu = Mock()
        m.pau = None
        m._make_voltage_array(0, -8)
        m.web_rate = RateController(event, clock=clock.now, sleeper=clock.advance)
        m.smu.read.side_effect = ["-2,-1e-9", "-2.1,-2e-9", "-1.9,-3e-9"]
        m._update_measurement_array(-2, 1)
        self.assertEqual(m.web_point_metadata["samples"], 3)
        self.assertAlmostEqual(m.web_point_metadata["voltage_measured"], -2)
        self.assertAlmostEqual(m.output_arr[-1][2], -2e-9)
        count = len(m.measurement_arr)
        def stop_read():
            event.set()
            return "-4,-1e-9"
        m.smu.read.side_effect = stop_read
        with self.assertRaises(SweepStopped):
            m._update_measurement_array(-4, 2)
        self.assertEqual(len(m.measurement_arr), count)

    def test_parallel_circuit_readback_is_required(self):
        lcr = Mock()
        for reply in ("1", "unknown"):
            lcr.query.return_value = reply
            with self.subTest(reply=reply), self.assertRaisesRegex(RuntimeError, "CpRp"):
                hardware._configure_lcr_parallel(lcr)
        lcr.query.return_value = "0"
        hardware._configure_lcr_parallel(lcr)
        lcr.write.assert_called_with(":MEAS:EQU-CCT PAR")

    def test_single_pad_qc_runs_shared_schedule_and_stopped_shutdown_at_rate_cap(self):
        clock = Clock()
        event = Event(clock)
        source = Mock()
        source.voltage = 0
        writes = []
        def write(v):
            source.voltage = v
            writes.append((clock.now(), v))
        source.set_voltage.side_effect = write
        source.read.side_effect = lambda: f"{source.voltage},1e-9"
        source.get_output.return_value = "OFF"
        backend = Mock()
        records = []
        def emit(name, payload):
            records.append((name, payload))
            if name == "point" and payload["voltage"] == -4:
                event.set()
        with tempfile.TemporaryDirectory() as directory:
            config = normalize_config(dict(measurement_system="single_pad", sweep_profile="qc", qc_ufd=1,
                                           qc_ubd=8, pau_enabled=False, result_path=directory, startup_delay=0))
            with patch.object(single_pad, "_hardware_session", return_value=nullcontext()), \
                 patch.object(single_pad, "_open_and_configure", side_effect=lambda c, d, b, e, **kwargs: d.update(smu=source)), \
                 patch.object(single_pad.importlib, "import_module", return_value=SimpleNamespace(InstrumentBackend=lambda: backend)), \
                 patch.object(single_pad.time, "monotonic", side_effect=clock.now), \
                 patch.object(single_pad.time, "sleep", side_effect=clock.advance):
                single_pad.run_measurement(config, event, emit)
        points = [p for name, p in records if name == "point"]
        self.assertEqual([p["voltage"] for p in points], [0, -2, -4])
        self.assertTrue(all(p["segment"] == "iv_low" for p in points))
        self.assertTrue(all(p["elapsed_since_command"] >= .5 for p in points))
        self.assertEqual(writes[-1][1], 0)
        for (ta, va), (tb, vb) in zip(writes, writes[1:]):
            self.assertGreaterEqual(tb-ta+1e-8, abs(vb-va)/5)
        source.set_voltage_ramp.assert_not_called()
        source.set_output.assert_called_with("OFF")
        self.assertNotIn("target_completed", [name for name, _ in records])


if __name__ == "__main__":
    unittest.main()
