"""Adapter tests never address a physical instrument or matrix gateway."""
from contextlib import nullcontext
import sys
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from lgad_web import hardware


class HardwareBoundaryTests(unittest.TestCase):
    def test_matrix_status_uses_monitor_for_gateway_and_control_for_pico(self):
        monitor = Mock()
        control = Mock()
        # Match the real gateway's port-specific command policy.
        control.gateway_ping.side_effect = AssertionError("gateway ping is not a control-port command")
        monitor.ping.side_effect = AssertionError("Pico ping is not a monitor-port command")
        clients = {"ws://matrix:8766": monitor, "ws://matrix:8765": control}
        factory = Mock(side_effect=lambda address, **_options: clients[address])
        module = SimpleNamespace(WebSocketClientSync=factory)
        with patch.object(hardware, "_hardware_session", return_value=nullcontext()), patch.object(hardware.importlib, "import_module", return_value=module):
            result = hardware.matrix_action("status", "ws://matrix:8765")
        self.assertEqual([call.args[0] for call in factory.call_args_list], list(clients))
        monitor.gateway_ping.assert_called_once_with()
        control.ping.assert_called_once_with()
        for client in (monitor, control):
            client.connect.assert_called_once_with()
            client.close.assert_called_once_with()
            for forbidden in ("reset", "on", "off", "alloff", "off_all"):
                getattr(client, forbidden).assert_not_called()

    def test_matrix_status_closes_every_open_client_on_ping_failure(self):
        for failing_client, expected_connections in (("monitor", 1), ("control", 2)):
            with self.subTest(failing_client=failing_client):
                monitor, control = Mock(), Mock()
                if failing_client == "monitor":
                    monitor.gateway_ping.side_effect = RuntimeError("gateway unavailable")
                else:
                    control.ping.side_effect = RuntimeError("Pico unavailable")
                factory = Mock(side_effect=[monitor, control])
                module = SimpleNamespace(WebSocketClientSync=factory)
                with patch.object(hardware, "_hardware_session", return_value=nullcontext()), patch.object(hardware.importlib, "import_module", return_value=module):
                    with self.assertRaisesRegex(RuntimeError, "unavailable"):
                        hardware.matrix_action("status", "ws://matrix:8765")
                self.assertEqual(factory.call_count, expected_connections)
                monitor.close.assert_called_once_with()
                if expected_connections == 2:
                    control.close.assert_called_once_with()
                else:
                    control.close.assert_not_called()

    def test_monitor_uri_keeps_scheme_credentials_ipv6_and_custom_path(self):
        for control, expected in (
            ("ws://matrix:8765/control", "ws://matrix:8766"),
            ("wss://user:password@[::1]:8765/control/", "wss://user:password@[::1]:8766"),
            ("wss://matrix:8765/custom?token=abc", "wss://matrix:8766/custom?token=abc"),
        ):
            with self.subTest(control=control):
                self.assertEqual(hardware._matrix_monitor_uri(control), expected)

    def test_stop_cannot_be_cleared_by_legacy_runner(self):
        event = threading.Event()
        latch = hardware._StopLatch(event)
        latch.set()
        latch.clear()
        self.assertTrue(latch.is_set())
        self.assertTrue(latch.wait(0))

    def test_lcr_response_rejects_partial_corruption_and_nonfinite_values(self):
        self.assertEqual(hardware._strict_lcr_values("1.2e-12, 1e9"), (1.2e-12, 1e9))
        for raw in ("garbage,123", "123,garbage", "nan,123", "1,inf", "-1e-30,1", "1", "1,2,3"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                hardware._strict_lcr_values(raw)

    def test_missing_engine_is_reported_without_importing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(hardware.engine_available(directory))

    def test_stop_before_run_never_acquires_hardware(self):
        event = threading.Event()
        event.set()
        with patch.object(hardware, "_hardware_session") as session:
            hardware.run_measurement({}, event, Mock())
        session.assert_not_called()

    def test_iv_never_connects_matrix_until_smu_output_is_verified_off(self):
        from lgad_web.config import normalize_config

        config = normalize_config({"sweep_profile": "manual", "mode": "hardware", "pau_enabled": False})
        for reply in ("1", "invalid", OSError("SMU readback unavailable")):
            with self.subTest(reply=reply):
                runner = Mock()
                runner.smu.get_output.return_value = reply
                if isinstance(reply, Exception):
                    runner.smu.get_output.side_effect = reply
                module = SimpleNamespace(IV_sw=Mock(return_value=runner))
                measurement = Mock(web_shutdown_errors=[])
                classes = (Mock(return_value=measurement), Mock(), Mock(), Mock())
                with patch.object(hardware, "_hardware_session", return_value=nullcontext()), patch.object(hardware.importlib, "import_module", return_value=module), patch.object(hardware, "_safe_measurement_classes", return_value=classes):
                    with self.assertRaisesRegex((RuntimeError, OSError), "SMU"):
                        hardware.run_measurement(config, threading.Event(), Mock())
                module.IV_sw.assert_called_once_with(None, False)
                runner._ensure_instruments.assert_called_once_with()
                runner.set_switching_matrix.assert_not_called()
                runner.measure_channel.assert_not_called()
                runner.smu.set_output.assert_not_called()
                runner.close.assert_called_once_with()

    def test_desktop_guard_precedes_engine_or_lock_access(self):
        with patch.object(hardware, "hardware_block_reason", return_value="desktop busy"), patch.object(hardware, "_prepare_engine") as prepare:
            with self.assertRaisesRegex(RuntimeError, "desktop busy"):
                with hardware._hardware_session():
                    self.fail("must not acquire hardware")
        prepare.assert_not_called()

    def test_hardware_lock_excludes_another_session(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(hardware, "LOCK_DIRECTORY", Path(directory)), patch.object(hardware, "hardware_block_reason", return_value=None), patch.object(hardware, "_prepare_engine"):
            with hardware._hardware_session():
                with self.assertRaisesRegex(RuntimeError, "Another LGAD"):
                    with hardware._hardware_session():
                        self.fail("a second hardware owner was allowed")
            # A failed contender must not release the first owner's lock, and
            # normal exit must release it for a later acquisition.
            with hardware._hardware_session():
                pass

    def test_wrong_instrument_and_matrix_action_are_rejected_before_access(self):
        with patch.object(hardware, "_hardware_session") as session:
            with self.assertRaises(ValueError):
                hardware.discover("unknown")
            with self.assertRaises(ValueError):
                hardware.matrix_action("reset", "https://example.com")
            with self.assertRaises(ValueError):
                hardware.matrix_action("unknown", "ws://matrix:8765")
        session.assert_not_called()


@unittest.skipUnless(hardware.engine_available(), "existing engine checkout is not installed")
class SafeLegacyMeasurementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hardware._prepare_engine()
        cls.SafeIV, cls.SafeCV, cls.SafePAU, cls.StrictLCR = hardware._safe_measurement_classes()

    def test_cv_stop_during_initial_wait_does_not_enable_or_sweep_again(self):
        measurement = self.SafeCV()
        event = threading.Event()
        measurement.event = hardware._StopLatch(event)
        measurement.initial_voltage = 0
        measurement.final_voltage = -2
        measurement.voltage_step = 1
        measurement.ranges_with_steps = [(0, -2, 1)]
        measurement.return_sweep = False
        measurement.lcr = Mock()
        measurement.web_current_compliance = 1e-5
        measured = []
        measurement._update_measurement_array = lambda voltage, index: measured.append(voltage)
        measurement.save_results = Mock()
        measurement.event.wait = lambda timeout: event.set()

        measurement.start_measurement()
        measurement.measurement_thread.join_and_raise()

        self.assertTrue(event.is_set())
        self.assertEqual(measured, [])
        measurement.save_results.assert_not_called()
        self.assertEqual(measurement.lcr.set_output.call_args_list[-1].args, ("OFF",))

    def test_stop_before_iv_start_does_not_enable_output(self):
        measurement = self.SafeIV()
        event = threading.Event()
        event.set()
        measurement.event = hardware._StopLatch(event)
        measurement.smu = Mock()
        measurement.smu.get_output.return_value = "0"
        measurement.start_measurement(reset_event=True)
        measurement.measurement_thread.join_and_raise()
        self.assertTrue(event.is_set())
        self.assertFalse(any(call.args == ("on",) for call in measurement.smu.set_output.call_args_list))

    def test_cv_checks_stop_before_first_point(self):
        measurement = self.SafeCV()
        event = threading.Event()
        event.set()
        measurement.event = hardware._StopLatch(event)
        measurement.voltage_array = [0, -1, -2]
        measurement._update_measurement_array = Mock()
        measurement._ensure_output_off = Mock()
        measurement._measure()
        measurement._update_measurement_array.assert_not_called()
        measurement._ensure_output_off.assert_called_once()

    def test_bad_lcr_value_cannot_be_emitted_as_valid_point(self):
        meter = self.StrictLCR()
        meter.sleep = Mock()
        meter.query = Mock(return_value="garbage,123")
        with self.assertRaises(ValueError):
            meter.measure()

    def test_real_iv_and_cv_use_browser_voltage_plan_and_exact_endpoints(self):
        from lgad_web.config import voltage_plan
        for measurement_type in (self.SafeIV, self.SafeCV):
            for start, end, step, returning, expected in (
                (0, -10, 3, False, [0, -3, -6, -9, -10]),
                (-2, -8, 3, True, [-2, -5, -8, -5, -2, 0]),
                (-10, -1, 4, True, [-10, -6, -2, -1, 0]),
                (-2, -2, 1, False, [-2]),
                (-2, -2, 1, True, [-2, -1, 0]),
            ):
                with self.subTest(kind=measurement_type.__name__, start=start, end=end, returning=returning):
                    measurement = measurement_type()
                    measurement.voltage_step = step
                    measurement.return_sweep = returning
                    measurement.n_data_drawn = 9
                    measurement.data_index_to_draw = 9
                    measurement._make_voltage_array(start, end)
                    self.assertEqual(measurement.voltage_array, expected)
                    self.assertEqual(measurement.voltage_array, voltage_plan({"start_voltage": start, "end_voltage": end, "voltage_step": step, "return_sweep": returning}))
                    self.assertEqual(measurement.n_measurement_points, len(expected))
                    self.assertEqual(measurement.n_data_drawn, 0)
                    self.assertEqual(measurement.data_index_to_draw, 0)
                    measurement.set_status_str(len(expected) - 1)
                    self.assertEqual(measurement.status, f"{len(expected)}/{len(expected)} processed")

    def test_shutdown_attempts_every_cv_action_and_raises_if_one_fails(self):
        measurement = self.SafeCV()
        measurement.lcr = Mock()
        measurement.pau = Mock()
        measurement.lcr.set_dc_voltage.side_effect = OSError("LCR not acknowledged")
        measurement.pau.set_voltage.side_effect = OSError("PAU not acknowledged")
        measurement.voltage_array = []
        with self.assertRaisesRegex(RuntimeError, "output shutdown command failed"):
            measurement._measure()
        measurement.pau.set_output.assert_called_once_with("OFF")
        measurement.lcr.set_output.assert_called_once_with("OFF")
        self.assertEqual(len(measurement.web_shutdown_errors), 2)
        self.assertFalse(measurement.measurement_in_progress)

    def test_iv_shutdown_tries_direct_zero_and_output_off_after_ramp_failure(self):
        measurement = self.SafeIV()
        measurement.smu = Mock()
        measurement.smu.get_output.return_value = "0"
        measurement.smu.set_voltage_ramp.side_effect = OSError("ramp failed")
        measurement.voltage_array = []
        with self.assertRaisesRegex(RuntimeError, "ramp failed"):
            measurement._measure()
        measurement.smu.set_voltage.assert_called_once_with(0)
        measurement.smu.set_output.assert_called_once_with("off")

    def test_2470_changes_limit_with_old_fixed_range_active(self):
        from lgad_ivcv.inst.Keithley2470 import Keithley2470
        from unittest.mock import call

        measurement = self.SafeIV()
        measurement.current_compliance = 0.001
        smu = measurement.smu = Mock(spec=Keithley2470)
        smu.get_output.return_value = "0"
        errors = iter(("5077,Prior range error", "0,No error", "0,No error"))
        smu.query.side_effect = lambda command: {
            ":SENS:CURR:RANG:AUTO?": "0",
            ":SENS:CURR:RANG?": "0.001",
        }[command] if command != ":SYST:ERR?" else next(errors)
        with patch("builtins.print") as log:
            measurement._initialize_smu()
        log.assert_called_once_with("Prior Keithley 2470 event: 5077,Prior range error", flush=True)
        smu.assert_has_calls([
            call.write(":SENS:CURR:RANG:AUTO ON"),
            call.set_current_limit(0.001),
            call.write(":SENS:CURR:RANG 0.001"),
            call.write(":SENS:CURR:RANG:AUTO OFF"),
        ])
        smu.set_output.assert_not_called()

    def test_iv_requires_compliance_readback_before_enabling_output(self):
        from unittest.mock import call

        for reply in ("1.000000e-6", "2e-6", "NaN", "invalid"):
            with self.subTest(reply=reply):
                measurement = self.SafeIV()
                measurement.current_compliance = 1e-6
                measurement.smu = Mock()
                measurement.smu.get_current_limit.return_value = reply
                measurement.smu.get_output.return_value = "0"
                measurement.event = Mock()
                measurement.event.is_set.return_value = False
                measurement._launch = Mock()
                if reply == "1.000000e-6":
                    measurement.start_measurement()
                    measurement.smu.assert_has_calls([
                        call.set_current_limit(1e-6), call.get_current_limit(),
                        call.set_voltage(0), call.set_output("on"),
                    ])
                else:
                    with self.assertRaisesRegex(RuntimeError, "current compliance readback"):
                        measurement.start_measurement()
                    measurement.smu.set_output.assert_called_once_with("off")
                    measurement._launch.assert_not_called()

    def test_iv_shutdown_reports_output_readback_failure(self):
        for reply in ("1", "invalid", OSError("SMU readback unavailable")):
            with self.subTest(reply=reply):
                measurement = self.SafeIV()
                measurement.smu = Mock()
                measurement.smu.get_output.return_value = reply
                if isinstance(reply, Exception):
                    measurement.smu.get_output.side_effect = reply
                measurement.voltage_array = []
                with self.assertRaisesRegex(RuntimeError, "Verify SMU output OFF"):
                    measurement._measure()
                measurement.smu.set_output.assert_called_once_with("off")
                measurement.smu.get_output.assert_called_once_with()

    def test_pau_full_initialization_sets_and_tracks_two_na_range(self):
        meter = self.SafePAU()
        meter.reset = Mock()
        meter.write = Mock()
        meter.current_range = 2e-6
        meter.initialize_full()
        self.assertIn(("CURR:RANG 2e-9",), [call.args for call in meter.write.call_args_list])
        self.assertEqual(meter.current_range, 2e-9)

    def test_adapter_emits_none_for_disabled_pau_in_both_measurement_kinds(self):
        from lgad_web.config import normalize_config
        for kind in ("IV", "CV"):
            with self.subTest(kind=kind):
                runner = Mock()
                runner.smu.get_output.return_value = "0"
                runner.prepare_output_directory.return_value = "/tmp/fake-lgad-output"

                def measure(targets, **callbacks):
                    callbacks["on_channel_start"](targets[0], 0, 1)
                    measurement = runner.iv if kind == "IV" else runner.cv
                    measurement.emit_data_point([0, 0, -1e-9] if kind == "IV" else [0, 2e-12, 1e9, 0])
                    callbacks["on_channel_complete"](targets[0], 0, 1)

                runner.measure_channel.side_effect = measure
                module = SimpleNamespace(IV_sw=Mock(return_value=runner), CV_sw=Mock(return_value=runner))
                emitted = []
                config = normalize_config({"sweep_profile": "manual", "kind": kind, "pau_enabled": False, "end_voltage": -10})
                fake_lcr = Mock()
                fake_lcr.query.return_value = "0,0"
                with patch.object(hardware, "_hardware_session", return_value=nullcontext()), patch.object(hardware.importlib, "import_module", return_value=module), patch.object(hardware, "_safe_measurement_classes", return_value=(self.SafeIV, self.SafeCV, self.SafePAU, Mock(return_value=fake_lcr))):
                    hardware.run_measurement(config, threading.Event(), lambda event, payload: emitted.append((event, payload)))
                point = next(payload for event, payload in emitted if event == "point")
                self.assertIsNone(point["current_pau"])
                self.assertEqual(point["target"], 0)
                runner.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
