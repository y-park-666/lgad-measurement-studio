"""C–V acquisition tests use fake instruments only; no transport is opened."""
import json
from contextlib import nullcontext
import math
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lgad_web import hardware
from lgad_web.config import normalize_config, voltage_plan
from lgad_web.cv_acquisition import AcquisitionStopped, cv_acquisition_plan, read_valid_batch, valid_lcr_pair


class ImmediateEvent:
    def __init__(self):
        self.stopped = False
        self.waits = []

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, seconds):
        self.waits.append(seconds)
        return self.stopped


class CVPlanTests(unittest.TestCase):
    def test_comparison_is_one_pixel_and_four_isolated_conditions(self):
        config = normalize_config({"sweep_profile": "manual", "kind": "CV", "cv_acquisition": "stability"})
        plan = cv_acquisition_plan(config)
        self.assertEqual(len(plan), 360)
        self.assertEqual(voltage_plan(config), [p["voltage"] for p in plan])
        blocks = [p for p in plan if p["block_start"]]
        self.assertEqual(len(blocks), 12)
        self.assertEqual([(p["profile"], p["lcr_speed"], p["settle_time"], p["samples"]) for p in blocks[:4]],
                         [("baseline", "MED", 0., 1), ("slow", "SLOW", 0., 1),
                          ("settled", "MED", .5, 1), ("averaged", "MED", 0., 10)])
        for change in ({"targets": [0, 1]}, {"selection_mode": "row"}, {"measurement_system": "single_pad"},
                       {"kind": "IV"}, {"pau_enabled": False}, {"return_sweep": True},
                       {"cv_hold_voltages": [-40, -40]}, {"cv_hold_readings": True},
                       {"cv_average_samples": 1}, {"cv_hold_voltages": [-501]}, {"cv_hold_interval": math.nan}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                normalize_config({"sweep_profile": "manual", **config, **change})

    def test_sweep_uses_the_actual_timing_averaging_and_speed(self):
        config = normalize_config({"sweep_profile": "manual", "kind": "CV", "end_voltage": -2, "iterations": 5,
                                   "settle_time": .5, "lcr_speed": "SLOW"})
        plan = cv_acquisition_plan(config)
        self.assertEqual([p["voltage"] for p in plan], [0., -1., -2.])
        self.assertTrue(all(p["samples"] == 5 and p["settle_time"] == .5 and p["lcr_speed"] == "SLOW" for p in plan))

    def test_cannot_allocate_an_unbounded_diagnostic_plan(self):
        for values in ({"cv_hold_readings": 10**9}, {"cv_average_samples": 10**9},
                       {"cv_hold_voltages": [math.inf]},
                       {"cv_hold_voltages": [-v for v in range(20)], "cv_hold_readings": 1000}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                cv_acquisition_plan({"cv_acquisition": "stability", **values})

    def test_matrix_cv_checks_supported_bias_limits_before_acquisition(self):
        self.assertEqual(normalize_config({"sweep_profile": "manual", "kind": "CV"})["current_compliance"], 25e-6)
        for limit in (25e-6, 250e-6, .0025):
            self.assertEqual(normalize_config({"sweep_profile": "manual", "kind": "CV", "current_compliance": limit})["current_compliance"], limit)
        for values in ({"current_compliance": .001}, {"current_compliance": .025, "end_voltage": -60}, {"end_voltage": -501}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                normalize_config({"sweep_profile": "manual", "kind": "CV", **values})

    def test_cv_requires_sources_off_before_connecting_or_routing_matrix(self):
        for lcr_bias, pau_output in (("1,0", "0"), ("0,0", "1")):
            with self.subTest(lcr_bias=lcr_bias, pau_output=pau_output):
                runner = Mock()
                lcr, pau = Mock(), Mock()
                lcr.query.return_value = lcr_bias
                pau.query.return_value = pau_output
                measurement = Mock(web_shutdown_errors=[])
                factories = (Mock(), Mock(return_value=measurement), Mock(return_value=pau), Mock(return_value=lcr))
                module = SimpleNamespace(CV_sw=Mock(return_value=runner))
                config = normalize_config({"sweep_profile": "manual", "kind": "CV", "mode": "hardware"})
                with patch.object(hardware, "_hardware_session", return_value=nullcontext()), \
                     patch.object(hardware.importlib, "import_module", return_value=module), \
                     patch.object(hardware, "_safe_measurement_classes", return_value=factories):
                    with self.assertRaisesRegex(RuntimeError, "OFF"):
                        hardware.run_measurement(config, threading.Event(), Mock())
                module.CV_sw.assert_called_once_with(None, False)
                runner.set_switching_matrix.assert_not_called()
                runner.measure_channel.assert_not_called()
                runner.close.assert_called_once()


class CVValidReadingTests(unittest.TestCase):
    def context(self):
        return {"target": 0, "voltage": -50., "profile": "averaged", "sample_index": 1,
                "voltage_changed_at": 0., "calibration_status": "unverified"}

    def test_invalid_attempts_are_recorded_and_never_count_as_averaging(self):
        replies = iter(["bad", "-2e-12,100", "nan,2", "4e-12,200", "8e-12,300"])
        records = []
        result = read_valid_batch(lambda: next(replies), 3, ImmediateEvent(),
                                 lambda event, data: records.append(data), self.context(), clock=lambda: 1.)
        self.assertAlmostEqual(result["capacitance"], 10e-12 / 3)
        self.assertEqual(result["resistance"], 200.)
        self.assertEqual(result["samples"], 3)
        self.assertGreater(result["capacitance_std"], 0)
        self.assertEqual([r["valid"] for r in records], [False, True, False, True, True])
        self.assertEqual([r["reading_index"] for r in records], [1, 1, 2, 2, 3])
        self.assertEqual([r["attempt_index"] for r in records], [1, 2, 1, 2, 1])
        self.assertEqual(records[1]["capacitance"], -2e-12)
        self.assertIn("time", records[0])
        self.assertTrue(records[0]["error"])
        json.dumps(records, allow_nan=False)

    def test_stop_mid_batch_preserves_raw_but_cannot_produce_partial_mean(self):
        stop = ImmediateEvent()
        records = []
        def emit(event, data):
            records.append(data)
            stop.set()
        with self.assertRaises(AcquisitionStopped):
            read_valid_batch(lambda: "1e-12,100", 5, stop, emit, self.context())
        self.assertEqual(len(records), 1)

    def test_failing_attempt_budget_is_separate_for_each_required_sample(self):
        reads = Mock(return_value="overload,100")
        records = []
        with self.assertRaisesRegex(RuntimeError, "valid reading 1/5 failed after 10 attempts"):
            read_valid_batch(reads, 5, ImmediateEvent(), lambda event, data: records.append(data), self.context())
        self.assertEqual(reads.call_count, 10)
        self.assertEqual(len(records), 10)

    def test_finite_overload_sentinels_are_rejected_without_absolute_c(self):
        self.assertEqual(valid_lcr_pair("-2e-12,-3"), (-2e-12, -3.))
        for raw in ("1e30,1", "1,-1e-30", "nan,1", "1,inf", "1,2,3"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                valid_lcr_pair(raw)


@unittest.skipUnless(hardware.engine_available(), "legacy engine not installed")
class MatrixCVHardwareFakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hardware._prepare_engine()
        _, cls.SafeCV, _, _ = hardware._safe_measurement_classes()

    def measurement(self, values=None, **changes):
        config = normalize_config({"sweep_profile": "manual", "kind": "CV", "end_voltage": -2, **changes})
        m = self.SafeCV()
        m.web_config = config
        m.web_emit = Mock()
        m.web_target = 0
        m.web_current_compliance = config["current_compliance"]
        m.event = ImmediateEvent()
        m.lcr = Mock()
        replies = iter(values or ["1e-12,100"] * 100)
        speed = {"value": config["lcr_speed"]}
        def lcr_write(command):
            if command.startswith(":MEAS:SPEED "):
                speed["value"] = command.rsplit(" ", 1)[1]
        m.lcr.write.side_effect = lcr_write
        def lcr_query(command):
            if command == ":MEAS:TRIG?":
                return next(replies)
            if command == ":MEAS:SPEED?":
                return str({"FAST": 1, "MED": 2, "SLOW": 3}[speed["value"]])
            if command == ":MEAS:FREQ?":
                return str(m.frequency)
            if command == ":MEAS:LEV?":
                return str(m.ac_level)
            return "0,0"
        m.lcr.query.side_effect = lcr_query
        m.pau = Mock()
        m.pau.read_autorange.return_value = "1e-9A,0,-2"
        m.pau.query.side_effect = lambda command: {":SOUR:VOLT:STAT?": "0", ":SOUR:VOLT?": "0",
                                                   ":SOUR:VOLT:RANG?": "10", ":SOUR:VOLT:ILIM?": str(config["current_compliance"])}[command]
        m._make_voltage_array(config["start_voltage"], config["end_voltage"])
        return m

    def test_actual_point_uses_settle_exact_valid_mean_and_metadata(self):
        m = self.measurement(["bad", "-2e-12,100", "4e-12,300"], iterations=2, lcr_speed="SLOW")
        received = []
        m.set_data_callback(received.append)
        m._update_measurement_array(-1., 1)
        self.assertEqual(m.pau.set_voltage.call_args_list[0].args, (-1.,))
        self.assertIn(.5, m.event.waits)
        self.assertEqual(m.lcr.query.call_count, 3)
        self.assertAlmostEqual(received[0][1], 1e-12)
        self.assertEqual(m.web_point_metadata["samples"], 2)
        self.assertEqual(m.web_point_metadata["voltage_source"], -2.)
        self.assertEqual(m.web_point_metadata["voltage"], -1.)
        self.assertEqual(m.web_emit.call_count, 3)

    def test_hold_readings_do_not_rewrite_voltage_or_apply_settle_again(self):
        m = self.measurement(cv_acquisition="stability", cv_hold_voltages=[-40], cv_hold_readings=2,
                             voltage_step=10, cv_hold_interval=.2)
        m._update_measurement_array(-40, 0)
        commands_before = m.pau.set_voltage.call_count
        m._update_measurement_array(-40, 1)
        self.assertEqual(m.pau.set_voltage.call_count, commands_before)
        self.assertEqual([c.args[0] for c in m.pau.set_voltage.call_args_list], [-10., -20., -30., -40.])
        self.assertIn(.2, m.event.waits)

    def test_all_four_profiles_follow_the_same_approach_and_isolate_each_change(self):
        m = self.measurement(cv_acquisition="stability", cv_hold_voltages=[-40], cv_hold_readings=2,
                             voltage_step=10, cv_average_samples=5)
        summaries = []
        m.set_data_callback(lambda data: summaries.append(dict(m.web_point_metadata)))
        m._measure()
        self.assertEqual(len(summaries), 8)
        self.assertEqual([p["profile"] for p in summaries],
                         ["baseline"] * 2 + ["slow"] * 2 + ["settled"] * 2 + ["averaged"] * 2)
        speed_writes = [c.args[0] for c in m.lcr.write.call_args_list if c.args[0].startswith(":MEAS:SPEED ")]
        self.assertEqual(speed_writes, [":MEAS:SPEED MED", ":MEAS:SPEED SLOW", ":MEAS:SPEED MED"])
        self.assertEqual(m.lcr.query.call_args_list.count(unittest.mock.call(":MEAS:SPEED?")), 4,
                         "Each stability profile gets a fresh speed readback, including unchanged MED.")
        self.assertEqual([p['lcr_speed'] for p in summaries],
                         ['MED'] * 2 + ['SLOW'] * 2 + ['MED'] * 4)
        raw = [c.args[1] for c in m.web_emit.call_args_list if c.args[0] == "cv_reading"]
        self.assertEqual([sum(p["profile"] == key for p in raw) for key in ("baseline", "slow", "settled", "averaged")], [2, 2, 2, 10])
        commands = [c.args[0] for c in m.pau.set_voltage.call_args_list]
        self.assertEqual(commands, [-10., -20., -30., -40.] + [-30., -20., -10., 0., -10., -20., -30., -40.] * 3 + [0])
        self.assertEqual(m.event.waits.count(.5), 1)
        self.assertTrue(all(p["samples"] == (5 if p["profile"] == "averaged" else 1) for p in summaries))
        self.assertEqual(m.pau.set_output.call_args_list[-1].args, ("OFF",))

    def test_stop_during_settle_emits_no_summary_or_raw_read(self):
        m = self.measurement(iterations=5)
        m.event.wait = lambda seconds: m.event.set() or True
        m.set_data_callback(Mock())
        with self.assertRaises(AcquisitionStopped):
            m._update_measurement_array(-1., 1)
        m.lcr.query.assert_not_called()
        m.data_callback.assert_not_called()

    def test_real_point_loop_stops_mid_average_keeps_raw_and_shuts_down(self):
        m = self.measurement(iterations=5)
        raw = []
        def emit(event, data):
            if event == "cv_reading":
                raw.append(data)
                m.event.set()
        m.web_emit = emit
        m.set_data_callback(Mock())
        m._measure()
        self.assertEqual(len(raw), 1)
        self.assertTrue(raw[0]["valid"])
        self.assertEqual(m.measurement_arr, [])
        m.data_callback.assert_not_called()
        self.assertEqual(m.pau.set_output.call_args_list[-1].args, ("OFF",))

    def test_stop_during_ramp_does_not_reach_requested_voltage(self):
        m = self.measurement(cv_acquisition="stability", cv_hold_voltages=[-40], cv_hold_readings=2, voltage_step=10)
        m.pau.set_voltage.side_effect = lambda v: m.event.set()
        with self.assertRaises(AcquisitionStopped):
            m._update_measurement_array(-40., 0)
        self.assertEqual([c.args[0] for c in m.pau.set_voltage.call_args_list], [-10.])

    def test_stop_during_compliance_readback_cannot_enable_output(self):
        m = self.measurement()
        original = m.pau.query.side_effect
        def query(command):
            if command == ":SOUR:VOLT:ILIM?":
                m.event.set()
            return original(command)
        m.pau.query.side_effect = query
        m._launch = Mock()
        m.start_measurement()
        self.assertFalse(any(c.args == ("ON",) for c in m.pau.set_output.call_args_list))

    def test_current_limit_mismatch_fails_before_enable_and_shuts_down(self):
        m = self.measurement()
        original = m.pau.query.side_effect
        m.pau.query.side_effect = lambda c: "0.0025" if c == ":SOUR:VOLT:ILIM?" else original(c)
        with self.assertRaisesRegex(RuntimeError, "current compliance readback"):
            m.start_measurement()
        self.assertFalse(any(c.args == ("ON",) for c in m.pau.set_output.call_args_list))
        self.assertTrue(any(c.args == ("OFF",) for c in m.pau.set_output.call_args_list))

    def test_shutdown_off_readback_failure_is_reported(self):
        m = self.measurement()
        original = m.pau.query.side_effect
        m.pau.query.side_effect = lambda c: "1" if c == ":SOUR:VOLT:STAT?" else original(c)
        m.voltage_array = []
        with self.assertRaisesRegex(RuntimeError, "Verify PAU 0 V/output OFF"):
            m._measure()


if __name__ == "__main__":
    unittest.main()
