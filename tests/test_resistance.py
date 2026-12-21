"""WK43100 resistance tests using a fake instrument transport."""

from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lgad_web.resistance import LCR_RESOURCE, create_resistance_result


class FakeLCR:
    def __init__(self, readings=(), *, bias="0,0", half_volt_writes_allowed=2):
        self.readings = iter(readings)
        self.bias = bias
        self.bias_setpoint = 0.0
        self.half_volt_writes_allowed = half_volt_writes_allowed
        self.function = "C"
        self.function_2 = "R"
        self.circuit = "PAR"
        self.frequency = 1000
        self.ac_level = 0.10
        self.dc_level = 1.0
        self.range_code = 3
        self.writes = []
        self.triggers = []

    def query(self, command):
        if command == ":MEAS:TRIG?":
            self.triggers.append((self.function, self.circuit, self.frequency, self.ac_level,
                                  self.bias, self.bias_setpoint))
            reading = next(self.readings)
            if isinstance(reading, Exception):
                raise reading
            return reading
        return {
            "*IDN?": "WAYNE KERR, 43100, TEST, 5.0.4LC",
            ":MEAS:BIAS-STAT?": self.bias,
            ":MEAS:V-BIAS?": str(self.bias_setpoint),
            ":MEAS:NUM-OF-TESTS?": "1",
            ":MEAS:FUNC1?": {"RDC": "11", "R": "8", "C": "0"}[self.function],
            ":MEAS:LEV?": str(self.dc_level if self.function == "RDC" else self.ac_level),
            ":MEAS:RANGE?": str(self.range_code),
            ":MEAS:FUNC2?": {"R": "8", "OFF": "11"}[self.function_2],
            ":MEAS:FREQ?": str(self.frequency),
            ":MEAS:EQU-CCT?": {"PAR": "0", "SER": "1"}[self.circuit],
        }[command]

    def write(self, command):
        self.writes.append(command)
        setting, value = command.split()
        if setting == ":MEAS:FUNC1":
            self.function = value
        elif setting == ":MEAS:FUNC2":
            self.function_2 = value
        elif setting == ":MEAS:FREQ":
            self.frequency = float(value)
        elif setting == ":MEAS:EQU-CCT":
            self.circuit = value
        elif setting == ":MEAS:BIAS":
            if value in ("ON", "OFF"):
                self.bias = f"{int(value == 'ON')},0"
            elif value != "VINT":
                raise AssertionError(f"Unexpected WK43100 bias source: {value}")
        elif setting == ":MEAS:V-BIAS":
            if self.bias != "0,0":
                raise AssertionError("WK43100 bias voltage must be configured while OFF.")
            requested = float(value.removesuffix("V"))
            if requested != 0.5 or self.writes.count(":MEAS:V-BIAS 0.5V") <= self.half_volt_writes_allowed:
                self.bias_setpoint = requested
        elif setting == ":MEAS:LEV" and self.function == "RDC":
            self.dc_level = float(value)
        elif setting == ":MEAS:LEV":
            self.ac_level = float(value)
        elif setting == ":MEAS:RANGE":
            self.range_code = 0 if value == "AUTO" else int(value)
        else:
            raise AssertionError(f"Unexpected write: {command}")


class ResistanceTests(unittest.TestCase):
    def test_simulation_never_opens_hardware(self):
        with patch("lgad_web.resistance._measure_hardware") as hardware:
            result = create_resistance_result({"samples": 5, "sample_name": " A "})
        hardware.assert_not_called()
        self.assertEqual(result["mode"], "simulation")
        self.assertEqual(result["sample_name"], "A")
        self.assertEqual(result["valid_count"], 5)
        self.assertIsNone(result["settings_restored"])

    def test_invalid_requests_never_open_hardware(self):
        with patch("lgad_web.resistance._measure_hardware") as hardware:
            for payload, enabled in (
                ({"mode": "hardware"}, True),
                ({"mode": "hardware", "direct_connection_confirmed": True}, False),
                ({"mode": "hardware", "direct_connection_confirmed": 1}, True),
                ({"samples": True}, False),
                ({"samples": 21}, False),
                ({"drive_level_v": 0.1}, False),
            ):
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    create_resistance_result(payload, allow_hardware=enabled)
        hardware.assert_not_called()

    def run_fake(self, lcr, *, samples, options=None, before_measure=None, on_reading=None):
        backend = Mock()
        backend.open_resource.return_value = lcr
        with patch("lgad_web.resistance._hardware_session", return_value=nullcontext()), \
             patch("lgad_web.resistance.install_backend_transport"), \
             patch("lgad_web.resistance.configure_command_termination", return_value=True), \
             patch("lgad_web.resistance.time.sleep"), \
             patch("lgad_web.resistance.importlib.import_module",
                   return_value=SimpleNamespace(InstrumentBackend=lambda: backend)):
            try:
                return create_resistance_result(
                    {"mode": "hardware", "drive_level_v": 2, "samples": samples,
                     "direct_connection_confirmed": True, **(options or {})},
                    allow_hardware=True,
                    before_measure=before_measure,
                    on_reading=on_reading,
                )
            finally:
                backend.open_resource.assert_called_once_with(LCR_RESOURCE)
                backend.close.assert_called_once()

    def test_hardware_keeps_statuses_and_restores_both_modes(self):
        lcr = FakeLCR(("+2250.0,", "O\\R,", "bad,", "+2252.0,"))
        result = self.run_fake(lcr, samples=4)
        self.assertEqual([row["status"] for row in result["readings"]],
                         ["ok", "overrange", "invalid", "ok"])
        self.assertEqual(result["median_ohm"], 2251.0)
        self.assertTrue(result["settings_restored"])
        self.assertEqual((lcr.function, lcr.ac_level, lcr.dc_level, lcr.range_code),
                         ("C", 0.10, 1.0, 3))
        self.assertEqual(lcr.writes, [":MEAS:FUNC1 RDC", ":MEAS:LEV 2", ":MEAS:RANGE AUTO",
                                     ":MEAS:LEV 1", ":MEAS:RANGE 3", ":MEAS:FUNC1 C"])

    def test_transport_exception_still_restores_settings(self):
        lcr = FakeLCR((OSError("transport timeout"),))
        with self.assertRaisesRegex(RuntimeError, "transport timeout"):
            self.run_fake(lcr, samples=1)
        self.assertEqual((lcr.function, lcr.ac_level, lcr.dc_level, lcr.range_code),
                         ("C", 0.10, 1.0, 3))

    def test_on_bias_refuses_without_writes(self):
        lcr = FakeLCR(bias="1,2")
        with self.assertRaisesRegex(RuntimeError, "OFF/0 V"):
            self.run_fake(lcr, samples=1)
        self.assertEqual(lcr.writes, [])

    def test_ac_bias_keeps_ac_conditions_through_two_points_and_restores(self):
        lcr = FakeLCR(("2200,", "2210,", "O/R,", "2240,"))
        snapshots = []
        before_measure = Mock()

        def save_snapshot(result):
            self.assertEqual(lcr.bias, "0,0")
            snapshots.append(result)

        result = self.run_fake(lcr, samples=2, options={"kind": "ac_bias", "frequency_hz": 2000,
                                                       "ac_drive_v": 0.02},
                               before_measure=before_measure, on_reading=save_snapshot)
        before_measure.assert_called_once_with()
        self.assertEqual([group["bias_setpoint_v"] for group in result["groups"]], [0.0, 0.5])
        self.assertEqual([group["median_ohm"] for group in result["groups"]], [2205, 2240])
        self.assertEqual([group["valid_count"] for group in result["groups"]], [2, 1])
        self.assertEqual(lcr.triggers, [("R", "SER", 2000, .02, "1,0", 0.0)] * 2
                         + [("R", "SER", 2000, .02, "1,0", 0.5)] * 2)
        self.assertEqual((lcr.function, lcr.function_2, lcr.circuit, lcr.frequency, lcr.ac_level, lcr.range_code),
                         ("C", "R", "PAR", 1000, 0.10, 3))
        self.assertEqual((lcr.bias, lcr.bias_setpoint), ("0,0", 0.0))
        self.assertTrue(result["settings_restored"])
        self.assertTrue(result["internal_bias_off"])
        self.assertEqual(len(snapshots[0]["groups"][0]["readings"]), 2)
        self.assertIsNone(snapshots[0]["groups"][1]["bias_setpoint_v"])
        self.assertEqual(len(snapshots), 2)

    def test_ac_failure_mid_group_saves_after_bias_is_off(self):
        lcr = FakeLCR(("2200,", OSError("readback interrupted")))
        snapshots = []

        def save_snapshot(result):
            self.assertEqual(lcr.bias, "0,0")
            snapshots.append(result)

        with self.assertRaisesRegex(RuntimeError, "readback interrupted"):
            self.run_fake(lcr, samples=2, options={"kind": "ac_bias"}, on_reading=save_snapshot)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]["groups"][0]["valid_count"], 1)

    def test_ac_bias_readback_mismatch_never_enables_second_bias(self):
        lcr = FakeLCR(("2200,",), half_volt_writes_allowed=1)
        snapshots = []
        with self.assertRaisesRegex(RuntimeError, "did not verify for 0.5 V"):
            self.run_fake(lcr, samples=1, options={"kind": "ac_bias"}, on_reading=snapshots.append)
        self.assertEqual(lcr.writes.count(":MEAS:BIAS ON"), 1)
        self.assertEqual(len(lcr.triggers), 1)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual((lcr.bias, lcr.bias_setpoint, lcr.function), ("0,0", 0.0, "C"))

    def test_ac_bias_does_not_enable_firmware_ignoring_programmable_setpoint(self):
        lcr = FakeLCR(half_volt_writes_allowed=0)
        with self.assertRaisesRegex(RuntimeError, "did not verify for 0.5 V"):
            self.run_fake(lcr, samples=1, options={"kind": "ac_bias"})
        self.assertNotIn(":MEAS:BIAS ON", lcr.writes)
        self.assertEqual(lcr.triggers, [])
        self.assertEqual((lcr.bias, lcr.bias_setpoint, lcr.function), ("0,0", 0.0, "C"))

    def test_ac_rechecks_conditions_after_enabling_each_bias(self):
        class ShiftingLCR(FakeLCR):
            def write(self, command):
                super().write(command)
                if command == ":MEAS:BIAS ON" and self.bias_setpoint == .5:
                    self.frequency = 1050

        lcr = ShiftingLCR(("2200,",))
        with self.assertRaisesRegex(RuntimeError, "AC frequency"):
            self.run_fake(lcr, samples=1, options={"kind": "ac_bias"})
        self.assertEqual([trigger[-1] for trigger in lcr.triggers], [0.0])
        self.assertEqual((lcr.bias, lcr.bias_setpoint, lcr.frequency), ("0,0", 0.0, 1000))

    def test_ac_retries_bias_off_without_sending_another_enable(self):
        class SlowOffLCR(FakeLCR):
            def write(self, command):
                previous = self.bias
                super().write(command)
                if command == ":MEAS:BIAS OFF" and self.writes.count(command) == 1:
                    self.bias = previous

        lcr = SlowOffLCR(("2200,", "2230,"))
        result = self.run_fake(lcr, samples=1, options={"kind": "ac_bias"})
        self.assertEqual(lcr.writes.count(":MEAS:BIAS OFF"), 4)
        self.assertEqual(lcr.writes.count(":MEAS:BIAS ON"), 2)
        self.assertTrue(result["internal_bias_off"])

    def test_ac_bias_storage_failure_restores_measurement_and_bias(self):
        lcr = FakeLCR(("2200,", "2250,"))
        save = Mock(side_effect=[None, OSError("storage unavailable")])
        with self.assertRaisesRegex(RuntimeError, "storage unavailable"):
            self.run_fake(lcr, samples=1, options={"kind": "ac_bias"}, on_reading=save)
        self.assertEqual([trigger[-1] for trigger in lcr.triggers], [0.0, 0.5])
        self.assertEqual((lcr.bias, lcr.bias_setpoint, lcr.function), ("0,0", 0.0, "C"))

    def test_ac_invalid_conditions_do_not_prepare_storage_or_open_hardware(self):
        before_measure = Mock()
        for payload in ({"frequency_hz": 1010}, {"ac_drive_v": 0.012}, {"frequency_hz": 19},
                        {"ac_drive_v": 0.2}, {"frequency_hz": True}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                create_resistance_result({"kind": "ac_bias", **payload}, before_measure=before_measure)
        before_measure.assert_not_called()

    def test_simulation_ac_bias_uses_new_progress_and_preserves_existing_dc(self):
        snapshots = []
        result = create_resistance_result({"kind": "ac_bias", "samples": 3}, on_reading=snapshots.append)
        self.assertEqual(result["mode"], "simulation")
        self.assertEqual([group["valid_count"] for group in result["groups"]], [3, 3])
        self.assertEqual(len(snapshots), 6)
        self.assertEqual(result["frequency_hz"], 1000)
        self.assertEqual(result["ac_drive_v"], 0.01)
        self.assertEqual(create_resistance_result({})["kind"], "dc")
