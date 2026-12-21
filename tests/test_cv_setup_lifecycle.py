"""Actual WK wrapper lifecycle against an offline stateful resource, no devices."""
import threading
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lgad_web import hardware, transport
from lgad_web.transport import TransportSyncError
from lgad_web.cv_acquisition import AcquisitionStopped
from lgad_web.config import normalize_config


class ImmediateEvent(threading.Event):
    def __init__(self, operations):
        super().__init__()
        self.operations = operations

    def wait(self, seconds=None):
        self.operations.append(("wait", seconds))
        return self.is_set()


class StatefulResource:
    def __init__(self):
        self.parallel = "SER"
        self.speed = "FAST"
        self.bias = 0
        self.output = "OFF"
        self.ac_level = .1
        self.frequency = 1000.
        self.operations = []

    def write(self, command):
        self.operations.append(("write", command))
        token = command.upper().lstrip(":")
        if token.startswith("MEAS:EQU-CCT "):
            self.parallel = token.split()[-1]
        elif token.startswith("MEAS:SPEED "):
            self.speed = token.split()[-1]
        elif token.startswith("MEAS:V-BIAS "):
            self.bias = float(token.split()[-1].rstrip("V"))
        elif token.startswith("MEAS:BIAS "):
            self.output = token.split()[-1]
        elif token.startswith("MEAS:LEV "):
            self.ac_level = float(token.split()[-1])
        elif token.startswith("MEAS:FREQ "):
            self.frequency = float(token.split()[-1])

    def query(self, command):
        self.operations.append(("query", command))
        if command == "*IDN?":
            return "WAYNE KERR, 43100, 00000000, 5.0.4LC"
        if command == ":MEAS:EQU-CCT?":
            return "0" if self.parallel == "PAR" else "1"
        if command == ":MEAS:SPEED?":
            return {"MAX": "0", "FAST": "1", "MED": "2", "SLOW": "3"}[self.speed]
        if command == ":MEAS:BIAS-STAT?":
            return f"{0 if self.output == 'OFF' else 1},{self.bias}"
        if command == ":MEAS:FREQ?":
            return f"{self.frequency:+.6E}"
        if command == ":MEAS:LEV?":
            return f"{self.ac_level:+.6E}"
        raise AssertionError(f"Unexpected instrument query: {command}")


@unittest.skipUnless(hardware.engine_available(), "existing engine checkout unavailable")
class CvSetupLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hardware._prepare_engine()
        _, cls.SafeCV, _, cls.StrictLCR = hardware._safe_measurement_classes()

    def setUp(self):
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.resource = StatefulResource()
        self.lcr = self.StrictLCR()
        self.lcr._inst = self.resource
        self.lcr.sleep = Mock()
        self.event = ImmediateEvent(self.resource.operations)

    def prepare(self, speed="MED"):
        hardware._prepare_lcr_setup(self.lcr, ac_level=.1, frequency=10000,
                                   speed=speed, stop_event=self.event)

    def test_wk_linefeed_termination_is_registered_before_initial_identity_query(self):
        def configure(resource, termination):
            self.assertIs(resource, self.resource)
            self.resource.operations.append(("terminator", termination))
            return False  # Unhardened fake resource; registration performs no I/O.
        with patch.object(transport, "configure_command_termination", side_effect=configure, create=True):
            self.lcr._check_identity("GPIB0::6::INSTR")
        self.assertEqual(self.resource.operations[:2], [("terminator", "\n"), ("query", "*IDN?")])
        self.assertIn("43100", self.lcr.found_idn)

    def test_256_target_setup_soak_initializes_once_and_freshly_checks_every_target(self):
        for _ in range(256):
            self.prepare()
        ops = self.resource.operations
        self.assertEqual(self.lcr._web_configuration_generation, 1)
        self.assertEqual(ops.count(("write", ":MEAS:EQU-CCT PAR")), 1)
        self.assertEqual(ops.count(("write", ":MEAS:SPEED MED")), 1)
        self.assertEqual(ops.count(("query", ":MEAS:EQU-CCT?")), 256)
        self.assertEqual(ops.count(("query", ":MEAS:SPEED?")), 256)
        self.assertEqual(ops.count(("write", ":MEAS:LEV 0.1")), 1)
        self.assertEqual(ops.count(("write", ":MEAS:FREQ 10000")), 1)
        self.assertEqual(ops.count(("query", ":MEAS:LEV?")), 256)
        self.assertEqual(ops.count(("query", ":MEAS:FREQ?")), 256)
        self.assertGreaterEqual(ops.count(("query", ":MEAS:BIAS-STAT?")), 256)
        self.assertFalse(any("ON" == str(value).split()[-1] for operation, value in ops if operation == "write"))
        self.assertFalse(any("TRIG" in str(value) for _, value in ops))
        self.assertEqual((self.resource.bias, self.resource.output), (0, "OFF"))

    def test_legacy_each_target_initialization_uses_one_live_resource_generation(self):
        measurement = self.SafeCV()
        measurement.web_config = {"kind": "CV"}
        measurement.event = self.event
        measurement.lcr = self.lcr
        measurement.web_emit = Mock()
        for _ in range(4):
            measurement._initialize_lcr()
        self.assertEqual(self.lcr._web_configuration_generation, 1)
        replacement = StatefulResource()
        self.lcr._inst = replacement
        measurement._initialize_lcr()
        self.assertEqual(self.lcr._web_configuration_generation, 2)
        self.assertIn(("write", ":MEAS:EQU-CCT PAR"), replacement.operations)

    def test_front_panel_wrong_circuit_is_not_hidden_by_cached_initialization(self):
        self.prepare()
        before = self.resource.operations.count(("write", ":MEAS:EQU-CCT PAR"))
        self.resource.parallel = "SER"
        with self.assertRaisesRegex(RuntimeError, "CpRp"):
            self.prepare()
        self.assertEqual(self.resource.operations.count(("write", ":MEAS:EQU-CCT PAR")), before)
        self.assertEqual((self.resource.bias, self.resource.output), (0, "OFF"))

    def test_changed_speed_is_paced_and_verified_without_default_reset(self):
        self.prepare()
        start = len(self.resource.operations)
        self.prepare("SLOW")
        ops = self.resource.operations[start:]
        self.assertNotIn(("write", ":MEAS:SPEED MED"), ops)
        write = ops.index(("write", ":MEAS:SPEED SLOW"))
        query = ops.index(("query", ":MEAS:SPEED?"))
        self.assertIn(("wait", .1), ops[write + 1:query])
        self.assertEqual(self.resource.speed, "SLOW")
        self.assertEqual(self.lcr._web_configuration_generation, 1)

    def test_legacy_option_setters_and_prepare_share_generation_scoped_ac_commands(self):
        self.prepare()
        for _ in range(4):
            self.lcr.set_level(.1)
            self.lcr.set_freq(10000)
            self.prepare()
        ops = self.resource.operations
        self.assertEqual(ops.count(("write", ":MEAS:LEV 0.1")), 1)
        self.assertEqual(ops.count(("write", ":MEAS:FREQ 10000")), 1)
        self.assertEqual(ops.count(("query", ":MEAS:LEV?")), 5)
        self.assertEqual(ops.count(("query", ":MEAS:FREQ?")), 5)

    def test_front_panel_ac_change_is_detected_without_silently_rewriting_it(self):
        for name, changed, message in (("frequency", 11000., "frequency"), ("ac_level", .2, "AC level")):
            with self.subTest(name=name):
                self.prepare()
                setattr(self.resource, name, changed)
                before = len(self.resource.operations)
                with self.assertRaisesRegex(RuntimeError, message):
                    self.prepare()
                self.assertEqual(getattr(self.resource, name), changed)
                self.assertFalse(any(op == "write" and ("MEAS:LEV " in value or "MEAS:FREQ " in value)
                                     for op, value in self.resource.operations[before:]))
                self.assertIsNone(self.lcr._web_verified_ac_conditions)
                self.resource.frequency, self.resource.ac_level = 10000., .1

    def test_scalar_readback_rejects_shifted_nonfinite_and_unit_suffixed_values(self):
        for raw in ("0,0", "NaN", "INF", "1E999", "10000 Hz", "1_0000", "", "2;0.1"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                hardware._parse_lcr_scalar(raw)
        self.assertEqual(hardware._parse_lcr_scalar(" +1.000000E+04 "), 10000.)

    def test_malformed_ac_readback_requires_identity_resync_without_rewriting(self):
        self.prepare()
        original = self.resource.query
        bad_once = True
        def query(command):
            nonlocal bad_once
            if command == ":MEAS:FREQ?" and bad_once:
                bad_once = False
                return "0,0"
            return original(command)
        self.resource.query = query
        before = self.resource.operations.count(("write", ":MEAS:FREQ 10000"))
        with patch("lgad_web.transport.resynchronize_input", return_value=True) as recovery:
            self.prepare()
        recovery.assert_called_once_with(self.resource)
        self.assertEqual(self.resource.operations.count(("write", ":MEAS:FREQ 10000")), before)

    def test_reset_recall_resource_change_invalidate_ac_commands(self):
        self.prepare()
        for command in ("*RST", "*RCL 1"):
            with self.subTest(command=command):
                before = self.resource.operations.count(("write", ":MEAS:FREQ 10000"))
                if command == "*RST":
                    self.lcr.reset()
                else:
                    self.lcr.write(command)
                self.assertIsNone(self.lcr._web_commanded_frequency)
                self.prepare()
                self.assertEqual(self.resource.operations.count(("write", ":MEAS:FREQ 10000")), before + 1)
        self.lcr._inst = StatefulResource()
        self.prepare()
        self.assertIn(("write", ":MEAS:FREQ 10000"), self.lcr._inst.operations)

    def test_new_requested_conditions_are_applied_once_and_freshly_verified(self):
        self.prepare()
        for _ in range(3):
            hardware._prepare_lcr_setup(self.lcr, ac_level=.2, frequency=20000,
                                       speed="MED", stop_event=self.event)
        ops = self.resource.operations
        self.assertEqual(ops.count(("write", ":MEAS:LEV 0.2")), 1)
        self.assertEqual(ops.count(("write", ":MEAS:FREQ 20000")), 1)
        self.assertEqual(ops.count(("query", ":MEAS:LEV?")), 4)
        self.assertEqual(ops.count(("query", ":MEAS:FREQ?")), 4)
        self.assertEqual(self.lcr._web_verified_ac_conditions[2:], (.2, 20000.))

    def test_identity_latch_must_clear_before_ac_cache_can_be_reestablished(self):
        self.prepare()
        latched = {"value": True}
        def resync(resource):
            self.assertIs(resource, self.resource)
            latched["value"] = False
            return True
        with patch("lgad_web.transport.identity_unverified", side_effect=lambda resource: latched["value"]), \
             patch("lgad_web.transport.resynchronize_input", side_effect=resync) as recovery:
            self.prepare()
        recovery.assert_called_once_with(self.resource)
        self.assertEqual(self.lcr._web_configuration_generation, 2)
        self.assertEqual(self.resource.operations.count(("write", ":MEAS:FREQ 10000")), 2)
        self.assertEqual(self.resource.operations.count(("query", ":MEAS:FREQ?")), 2)

    def test_first_point_reuses_only_same_generation_verified_startup_speed(self):
        self.prepare()
        measurement = self.SafeCV()
        measurement.lcr = self.lcr
        measurement.event = self.event
        measurement.web_emit = Mock()
        before = len(self.resource.operations)
        measurement._set_speed("MED")
        self.assertEqual(len(self.resource.operations), before)
        self.lcr.write(":MEAS:SPEED FAST")
        before = self.resource.operations.count(("query", ":MEAS:SPEED?"))
        measurement._set_speed("MED")
        self.assertEqual(self.resource.operations.count(("query", ":MEAS:SPEED?")), before + 1)
        self.assertEqual(self.resource.speed, "MED")

    def test_unverified_identity_never_reuses_configuration_or_writes_settings(self):
        self.prepare()
        before = list(self.resource.operations)
        with patch("lgad_web.transport.identity_unverified", return_value=True), \
             patch("lgad_web.transport.resynchronize_input", return_value=False):
            with self.assertRaises(TransportSyncError):
                self.prepare()
        self.assertEqual(self.resource.operations, before)
        self.assertIsNone(self.lcr._web_initialized_generation)
        self.assertIsNone(self.lcr._web_verified_speed)
        self.assertIsNone(self.lcr._web_commanded_frequency)
        self.assertIsNone(self.lcr._web_commanded_ac_level)

    def test_explicit_reinitialization_invalidates_verified_speed_and_needs_fresh_readbacks(self):
        self.prepare()
        prior_queries = self.resource.operations.count(("query", ":MEAS:SPEED?"))
        self.lcr.initialize()
        self.assertIsNone(self.lcr._web_verified_speed)
        self.prepare()
        self.assertEqual(self.lcr._web_configuration_generation, 2)
        self.assertEqual(self.resource.operations.count(("query", ":MEAS:SPEED?")), prior_queries + 1)

    def test_outer_cancellation_before_start_keeps_cleanup_and_rejects_false_stop(self):
        for requested in (True, False):
            with self.subTest(requested=requested):
                event = threading.Event()
                measurement = Mock(web_shutdown_errors=[], web_point_metadata={})
                lcr = Mock()
                lcr.query.return_value = "0,0"
                runner = Mock()
                def initialize_then_stop(*args, **kwargs):
                    if requested:
                        event.set()
                    raise AcquisitionStopped()
                runner.measure_channel.side_effect = initialize_then_stop
                module = SimpleNamespace(CV_sw=Mock(return_value=runner))
                config = normalize_config({"kind": "CV", "sweep_profile": "manual", "selection_mode": "channel",
                                           "targets": [0], "pau_enabled": False, "end_voltage": -1})
                with patch.object(hardware, "_hardware_session", return_value=nullcontext()), \
                     patch.object(hardware.importlib, "import_module", return_value=module), \
                     patch.object(hardware, "_safe_measurement_classes", return_value=(Mock(), Mock(return_value=measurement), Mock(), Mock(return_value=lcr))), \
                     patch.object(transport, "install_backend_transport"):
                    if requested:
                        hardware.run_measurement(config, event, Mock())
                    else:
                        with self.assertRaises(AcquisitionStopped):
                            hardware.run_measurement(config, event, Mock())
                measurement._ensure_output_off.assert_called_once_with()
                runner.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
