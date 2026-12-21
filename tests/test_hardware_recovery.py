"""Shutdown recovery and resumed routing use fake transports, never devices."""
from contextlib import nullcontext
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lgad_web import hardware
from lgad_web.config import normalize_config
from lgad_web.cv_acquisition import read_valid_batch
from lgad_web.transport import (TransportProtocolError, TransportSyncError,
    TRANSPORT_RECOVERY_POLICY, LCR_COMMAND_TERMINATION_POLICY)


def fake_transport(resynchronize=None):
    return SimpleNamespace(install_backend_transport=Mock(),
                           TRANSPORT_RECOVERY_POLICY=TRANSPORT_RECOVERY_POLICY,
                           LCR_COMMAND_TERMINATION_POLICY=LCR_COMMAND_TERMINATION_POLICY,
                           identity_unverified=Mock(return_value=False),
                           resynchronize_input=resynchronize or Mock(return_value=True))


def fake_lcr(replies):
    return Mock(_inst=SimpleNamespace(address=6), query=Mock(side_effect=replies))


class SetupReadbackRecoveryTests(unittest.TestCase):
    def configure(self, lcr, resynchronize=None, *, speed=None, event=None, emit=None):
        resynchronize = resynchronize or Mock(return_value=True)
        with patch.dict(sys.modules, {"lgad_web.transport": fake_transport(resynchronize)}), patch.object(hardware.time, "sleep"):
            if speed is None:
                return hardware._configure_lcr_parallel(lcr, emit=emit, stop_event=event)
            return hardware._configure_lcr_speed(lcr, speed, emit=emit, stop_event=event)

    def test_recorded_newline_only_equivalent_circuit_reply_recovers_before_fresh_readback(self):
        from lgad_web.transport import parse_read_frame
        packet = bytes.fromhex("37000a2c300a30303030452b30300a322c202b352e35373638373838652b303738204c0001ffffffe001000004000000")
        data, status = parse_read_frame(packet, 256)
        self.assertEqual(data, b"\n")
        self.assertEqual(status["actual_bytes"], 1)
        ordering, replies = [], iter([data.decode(), "0"])
        lcr = fake_lcr([])
        lcr.query.side_effect = lambda command: ordering.append(command) or next(replies)
        resynchronize = Mock(side_effect=lambda resource: ordering.append("verified IDN resynchronization") or True)
        emit = Mock()
        self.assertEqual(self.configure(lcr, resynchronize, emit=emit), "PAR")
        self.assertEqual(ordering, [":MEAS:EQU-CCT?", "verified IDN resynchronization", ":MEAS:EQU-CCT?"])
        lcr.write.assert_called_once_with(":MEAS:EQU-CCT PAR")
        self.assertTrue(any("recovered" in call.args[1]["message"] for call in emit.call_args_list))

    def test_complete_wrong_equivalent_circuit_fails_without_rewriting_or_retry(self):
        for reply in ("1", "+1", "SER", "SERIES", "CSRS"):
            with self.subTest(reply=reply):
                lcr, resynchronize = fake_lcr([reply, "0"]), Mock(return_value=True)
                with self.assertRaisesRegex(RuntimeError, "CpRp"):
                    self.configure(lcr, resynchronize)
                self.assertEqual(lcr.query.call_count, 1)
                lcr.write.assert_called_once_with(":MEAS:EQU-CCT PAR")
                resynchronize.assert_not_called()

    def test_shifted_or_malformed_setting_replies_need_verified_resynchronization(self):
        for first in ("", "0,0", "2", "garbage", TransportProtocolError("invalid read frame")):
            with self.subTest(first=first):
                lcr, resynchronize = fake_lcr([first, "PAR"]), Mock(return_value=True)
                self.assertEqual(self.configure(lcr, resynchronize), "PAR")
                self.assertEqual(lcr.query.call_count, 2)
                resynchronize.assert_called_once_with(lcr._inst)

    def test_speed_has_the_same_recovery_and_does_not_accept_a_valid_wrong_speed(self):
        for first in ("", "PAR", "0,0"):
            with self.subTest(first=first):
                lcr, resynchronize = fake_lcr([first, "2"]), Mock(return_value=True)
                self.assertEqual(self.configure(lcr, resynchronize, speed="MED"), "MED")
                resynchronize.assert_called_once_with(lcr._inst)
                lcr.write.assert_called_once_with(":MEAS:SPEED MED")
        for reply in ("FAST", "1", "0", "SLOW", "3"):
            with self.subTest(reply=reply):
                lcr, resynchronize = fake_lcr([reply, "2"]), Mock(return_value=True)
                with self.assertRaisesRegex(RuntimeError, "speed"):
                    self.configure(lcr, resynchronize, speed="MED")
                self.assertEqual(lcr.query.call_count, 1)
                resynchronize.assert_not_called()

    def test_unverified_resynchronization_prevents_a_second_setup_query(self):
        for outcome in (False, TransportSyncError("identity did not match")):
            with self.subTest(outcome=outcome):
                lcr, resynchronize = fake_lcr(["", "0"]), Mock(return_value=outcome)
                if isinstance(outcome, Exception):
                    resynchronize.side_effect = outcome
                with self.assertRaisesRegex(TransportSyncError, "resynchronization failed"):
                    self.configure(lcr, resynchronize)
                self.assertEqual(lcr.query.call_count, 1)

    def test_three_attempts_remain_bounded_and_leave_cleanup_at_a_verified_boundary(self):
        lcr, resynchronize = fake_lcr(["", "0,0", ""]), Mock(return_value=True)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed after 3 attempts"):
            self.configure(lcr, resynchronize)
        self.assertEqual(lcr.query.call_count, 3)
        self.assertEqual(resynchronize.call_count, 3)

    def test_stop_before_setup_sends_no_command(self):
        from lgad_web.cv_acquisition import AcquisitionStopped
        event, lcr = threading.Event(), fake_lcr(["0"])
        event.set()
        with self.assertRaises(AcquisitionStopped):
            self.configure(lcr, event=event)
        lcr.write.assert_not_called()
        lcr.query.assert_not_called()

    def test_stop_during_recovery_delay_never_sends_the_next_query(self):
        from lgad_web.cv_acquisition import AcquisitionStopped
        event, lcr = threading.Event(), fake_lcr(["", "0"])
        def stop_after_failed_query(seconds):
            if lcr.query.call_count:
                event.set()
                return True
            return False
        event.wait = Mock(side_effect=stop_after_failed_query)
        resynchronize = Mock(return_value=True)
        with self.assertRaises(AcquisitionStopped):
            self.configure(lcr, resynchronize, event=event)
        self.assertEqual(lcr.query.call_count, 1)
        resynchronize.assert_called_once_with(lcr._inst)

    def test_stop_after_an_ambiguous_reply_still_resynchronizes_before_shutdown(self):
        from lgad_web.cv_acquisition import AcquisitionStopped
        event, lcr = threading.Event(), fake_lcr([])
        lcr.query.side_effect = lambda command: event.set() or "\n"
        resynchronize = Mock(return_value=True)
        with self.assertRaises(AcquisitionStopped):
            self.configure(lcr, resynchronize, event=event)
        self.assertEqual(lcr.query.call_count, 1)
        resynchronize.assert_called_once_with(lcr._inst)


class TriggerQueryRecoveryTests(unittest.TestCase):
    def batch(self, lcr, resynchronize):
        records = []
        with patch.dict(sys.modules, {"lgad_web.transport": fake_transport(resynchronize)}):
            result = read_valid_batch(lambda: hardware.safe_measurement_query(lcr), 1, Mock(is_set=lambda: False, wait=lambda seconds: False),
                                      lambda event, payload: records.append(payload), {"voltage_changed_at": 0.})
        return result, records

    def test_blank_or_malformed_transport_is_resynchronized_before_the_next_query(self):
        for first in ("", TransportProtocolError("malformed response frame")):
            with self.subTest(first=first):
                ordering = []
                replies = iter([first, "1e-12,1e9"])
                lcr = fake_lcr([])
                def query(command):
                    ordering.append("query")
                    response = next(replies)
                    if isinstance(response, Exception):
                        raise response
                    return response
                lcr.query.side_effect = query
                resynchronize = Mock(side_effect=lambda resource: ordering.append("resynchronize") or True)
                result, records = self.batch(lcr, resynchronize)
                self.assertEqual(ordering, ["query", "resynchronize", "query"])
                self.assertEqual(result["capacitance"], 1e-12)
                self.assertEqual([r["valid"] for r in records], [False, True])

    def test_failed_resynchronization_aborts_without_a_second_query(self):
        for first in ("", TransportProtocolError("malformed response frame")):
            with self.subTest(first=first):
                lcr = fake_lcr([first, "1e-12,1e9"])
                with self.assertRaises(TransportSyncError):
                    self.batch(lcr, Mock(side_effect=TransportSyncError("queue not empty")))
                self.assertEqual(lcr.query.call_count, 1)

    def test_complete_overrange_reply_uses_normal_pair_retry_without_resynchronization(self):
        lcr = fake_lcr(["O\\R,O\\R", "1e-12,1e9"])
        resynchronize = Mock()
        result, records = self.batch(lcr, resynchronize)
        self.assertEqual(result["samples"], 1)
        self.assertEqual([r["valid"] for r in records], [False, True])
        resynchronize.assert_not_called()

    def test_single_pad_does_not_retry_an_unrecovered_sync_error(self):
        from lgad_web.single_pad import _read_cv
        lcr, pau = Mock(), Mock()
        lcr.measure.side_effect = TransportSyncError("queue not empty")
        pau.read_autorange.return_value = "1e-9A,0,-10"
        with self.assertRaises(TransportSyncError):
            _read_cv({"iterations": 1}, {"lcr": lcr, "pau": pau}, threading.Event())
        lcr.measure.assert_called_once_with()


class OFFRecoveryTests(unittest.TestCase):
    def check(self, lcr, transport, emit=None):
        with patch.dict(sys.modules, {"lgad_web.transport": transport}), patch.object(hardware.time, "sleep"):
            hardware._require_lcr_bias_off(lcr, emit=emit)

    def test_fresh_off_response_passes_without_retry_or_resynchronization(self):
        lcr, transport = fake_lcr(["0,0"]), fake_transport()
        self.check(lcr, transport)
        self.assertEqual(lcr.query.call_count, 1)
        transport.resynchronize_input.assert_not_called()
        lcr.set_output.assert_not_called()

    def test_blank_then_fresh_off_resynchronizes_before_second_query(self):
        ordering = []
        replies = iter(["", "0,0"])
        lcr = fake_lcr([])
        lcr.query.side_effect = lambda command: ordering.append("query") or next(replies)
        resynchronize = Mock(side_effect=lambda resource: ordering.append("resynchronize") or True)
        emit = Mock()
        self.check(lcr, fake_transport(resynchronize), emit)
        self.assertEqual(ordering, ["query", "resynchronize", "query"])
        messages = [call.args[1]["message"] for call in emit.call_args_list]
        self.assertIn("response=''", messages[0])
        self.assertIn("elapsed=", messages[0])
        self.assertIn("verification 6", messages[0])
        self.assertIn("recovered", messages[-1])
        self.assertEqual(emit.call_args_list[-1].args[1]["level"], "warning")

    def test_malformed_response_is_never_treated_as_off(self):
        for bad in ("0", "0,garbage", "0,nan", "bad,0", "0,0,0"):
            with self.subTest(reply=bad):
                lcr, transport = fake_lcr([bad, "0,0"]), fake_transport()
                self.check(lcr, transport)
                self.assertEqual(lcr.query.call_count, 2)
                transport.resynchronize_input.assert_called_once_with(lcr._inst)

    def test_explicit_on_requires_zero_off_commands_and_a_new_off_reply(self):
        lcr, transport = fake_lcr(["1,10", "0,0"]), fake_transport()
        self.check(lcr, transport)
        lcr.set_dc_voltage.assert_called_once_with(0)
        lcr.set_output.assert_called_once_with("OFF")
        self.assertEqual(lcr.query.call_count, 2)
        transport.resynchronize_input.assert_not_called()

    def test_persistent_on_or_blank_fails_after_three_attempts(self):
        for reply in ("1,0", ""):
            with self.subTest(reply=reply):
                lcr, transport = fake_lcr([reply]*3), fake_transport()
                with self.assertRaisesRegex(RuntimeError, "remained unconfirmed after 3"):
                    self.check(lcr, transport)
                self.assertEqual(lcr.query.call_count, 3)
                if reply:
                    self.assertEqual(lcr.set_output.call_count, 2)
                else:
                    self.assertEqual(transport.resynchronize_input.call_count, 2)

    def test_failed_or_unconfirmed_resync_does_not_send_another_query(self):
        for result in (False, RuntimeError("drain incomplete")):
            with self.subTest(result=result):
                resynchronize = Mock(return_value=result)
                if isinstance(result, Exception):
                    resynchronize.side_effect = result
                lcr = fake_lcr(["", "0,0"])
                with self.assertRaisesRegex(RuntimeError, "resynchronization failed"):
                    self.check(lcr, fake_transport(resynchronize))
                self.assertEqual(lcr.query.call_count, 1)


@unittest.skipUnless(hardware.engine_available(), "existing engine checkout is not installed")
class AcquiredDataRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hardware._prepare_engine()
        _, cls.SafeCV, _, _ = hardware._safe_measurement_classes()

    def measurement(self, replies):
        measurement = self.SafeCV()
        measurement.web_config = {"sweep_profile": "manual", "selection_mode": "row"}
        measurement.web_target = 13
        measurement.web_selection_mode = "row"
        measurement.web_screening_target = 13
        measurement.web_emit = Mock()
        measurement.pau = None
        measurement.lcr = fake_lcr(replies)
        measurement.event = threading.Event()
        measurement.voltage_array = [0., -1.]
        measurement._update_measurement_array = lambda v, i: measurement.measurement_arr.append([v, 1e-12, 1e9, 0.])
        measurement.save_results = Mock()
        return measurement

    def run_thread(self, measurement, transport):
        with patch.dict(sys.modules, {"lgad_web.transport": transport}), patch.object(hardware.time, "sleep"):
            measurement._launch()
            measurement.measurement_thread.join_and_raise()

    def startup_measurement(self, replies):
        measurement = self.measurement(replies)
        measurement.web_config = {"sweep_profile": "qc", "selection_mode": "channel"}
        measurement.ac_level, measurement.frequency = .1, 10000
        measurement._make_voltage_array = Mock()
        measurement.web_plan = [{"lcr_speed": "MED"}]
        measurement._launch = Mock()
        measurement._ensure_output_off = Mock()
        measurement.event.wait = Mock(return_value=False)
        # Setting retries are isolated from the mandatory OFF readbacks, whose
        # number is intentionally independent of initialization reuse.
        settings = iter(replies)
        def query(command):
            if command == ":MEAS:BIAS-STAT?":
                return "0,0"
            if command == ":MEAS:FREQ?":
                return str(measurement.frequency)
            if command == ":MEAS:LEV?":
                return str(measurement.ac_level)
            return next(settings)
        measurement.lcr.query.side_effect = query
        return measurement

    def test_matrix_startup_recovers_before_source_enable_and_first_point_launch(self):
        m = self.startup_measurement(["\n", "0", "2"])
        resynchronize = Mock(return_value=True)
        with patch.dict(sys.modules, {"lgad_web.transport": fake_transport(resynchronize)}):
            m.start_measurement()
        resynchronize.assert_called_once_with(m.lcr._inst)
        m._launch.assert_called_once_with()
        m.lcr.set_output.assert_any_call("ON")
        m._ensure_output_off.assert_not_called()
        self.assertEqual([call.args[0] for call in m.lcr.query.call_args_list],
                         [":MEAS:BIAS-STAT?", ":MEAS:FREQ?", ":MEAS:LEV?", ":MEAS:EQU-CCT?", ":MEAS:EQU-CCT?", ":MEAS:SPEED?", ":MEAS:BIAS-STAT?"])

    def test_matrix_confirmed_wrong_circuit_never_enables_source_or_launches(self):
        m = self.startup_measurement(["SER"])
        with self.assertRaisesRegex(RuntimeError, "CpRp"):
            m.start_measurement()
        m._launch.assert_not_called()
        m._ensure_output_off.assert_called_once_with()
        self.assertFalse(any(call.args == ("ON",) for call in m.lcr.set_output.call_args_list))

    def test_matrix_stop_during_setup_recovers_for_cleanup_and_returns_without_launch(self):
        m = self.startup_measurement(["\n", "0"])
        def stop_after_failed_setting_query(seconds):
            if any(call.args == (":MEAS:EQU-CCT?",) for call in m.lcr.query.call_args_list):
                m.event.set()
                return True
            return False
        m.event.wait.side_effect = stop_after_failed_setting_query
        resynchronize = Mock(return_value=True)
        with patch.dict(sys.modules, {"lgad_web.transport": fake_transport(resynchronize)}):
            m.start_measurement()
        self.assertTrue(m.event.is_set())
        m._launch.assert_not_called()
        m._ensure_output_off.assert_called_once_with()
        resynchronize.assert_called_once_with(m.lcr._inst)
        self.assertFalse(any(call.args == ("ON",) for call in m.lcr.set_output.call_args_list))

    def test_acquired_points_are_saved_when_only_shutdown_verification_fails(self):
        m = self.measurement([""])
        with self.assertRaisesRegex(RuntimeError, "shutdown command failed"):
            self.run_thread(m, fake_transport(Mock(return_value=False)))
        self.assertEqual(len(m.measurement_arr), 2)
        m.save_results.assert_called_once_with()
        events = [call.args[0] for call in m.web_emit.call_args_list]
        self.assertIn("data_acquired", events)
        self.assertNotIn("target_shutdown_verified", events)
        acquired = next(call.args[1] for call in m.web_emit.call_args_list if call.args[0] == "data_acquired")
        self.assertTrue(acquired["acquired_complete"])
        self.assertEqual(acquired["screening_target"], 13)

    def test_recovered_blank_leaves_no_sticky_shutdown_error_and_saves_once(self):
        m = self.measurement(["", "0,0"])
        self.run_thread(m, fake_transport())
        self.assertEqual(m.web_shutdown_errors, [])
        m.save_results.assert_called_once_with()
        self.assertIn("target_shutdown_verified", [call.args[0] for call in m.web_emit.call_args_list])

    def test_primary_acquisition_error_survives_shutdown_and_export_errors(self):
        m = self.measurement([""])
        primary = ValueError("primary C/R acquisition failure")
        def acquire(v, i):
            m.measurement_arr.append([v, 1e-12, 1e9, 0.])
            raise primary
        m._update_measurement_array = acquire
        m.save_results.side_effect = OSError("export disk failure")
        with self.assertRaises(ValueError) as caught:
            self.run_thread(m, fake_transport(Mock(return_value=False)))
        self.assertIs(caught.exception, primary)
        self.assertEqual(m.web_export_errors, ["export disk failure"])
        self.assertEqual(len(m.web_shutdown_errors), 1)
        self.assertTrue(any("Saving acquired data also failed" in note for note in primary.__notes__))
        self.assertIn("export_error", [call.args[0] for call in m.web_emit.call_args_list])

    def test_pau_zero_off_verification_remains_required(self):
        m = self.measurement(["0,0"])
        m.pau = Mock()
        m.pau.query.side_effect = lambda command: "1" if command == ":SOUR:VOLT:STAT?" else "0"
        with self.assertRaisesRegex(RuntimeError, "Verify PAU 0 V/output OFF"):
            self.run_thread(m, fake_transport())
        m.save_results.assert_called_once_with()


class ResumeRoutingRecoveryTests(unittest.TestCase):
    def test_outer_cleanup_keeps_primary_exception_and_records_shutdown_separately(self):
        config = normalize_config({"sweep_profile": "manual", "selection_mode": "row", "targets": [0], "pau_enabled": False})
        primary = ValueError("original acquisition error")
        measurement = Mock(web_shutdown_errors=["LCR OFF remained unconfirmed"])
        runner = Mock()
        runner.smu.get_output.return_value = "0"
        runner.measure_rows.side_effect = primary
        module = SimpleNamespace(IV_sw=Mock(return_value=runner))
        events = []
        with patch.dict(sys.modules, {"lgad_web.transport": fake_transport()}), \
             patch.object(hardware, "_hardware_session", return_value=nullcontext()), \
             patch.object(hardware.importlib, "import_module", return_value=module), \
             patch.object(hardware, "_safe_measurement_classes", return_value=(Mock(return_value=measurement), Mock(), Mock(), Mock())):
            with self.assertRaises(ValueError) as caught:
                hardware.run_measurement(config, threading.Event(), lambda event, payload: events.append((event, payload)))
        self.assertIs(caught.exception, primary)
        self.assertEqual(primary.web_shutdown_errors, ["LCR OFF remained unconfirmed"])
        self.assertIn("shutdown_error", [name for name, _ in events])
        self.assertEqual(str(primary), "original acquisition error")

    def run_fake(self, targets):
        config = normalize_config({"sweep_profile": "manual", "kind": "CV", "selection_mode": "screening",
                                   "targets": list(range(32)), "pau_enabled": False, "end_voltage": -2})
        # The engine/config validate a resume against its checkpoint. This test
        # isolates the adapter's already-validated global target routing.
        config["targets"] = targets
        timeline, events = [], []
        measurement = Mock(web_shutdown_errors=[], web_point_metadata={})
        measurement.set_data_callback.side_effect = lambda callback: setattr(measurement, "callback", callback)
        lcr = Mock()
        lcr.query.side_effect = lambda command: timeline.append("verified_off") or "0,0"
        runner = Mock()
        runner.prepare_output_directory.return_value = "/fake/resume"
        runner.set_switching_matrix.side_effect = lambda uri: timeline.append("matrix_connect")
        def rows(targets, **callbacks):
            for index, target in enumerate(targets):
                callbacks["on_row_start"](target, index, len(targets))
                timeline.append(("route_row", target))
                measurement.callback([0, 1e-12, 1e9, 0])
                callbacks["on_row_complete"](target, index, len(targets))
        def columns(targets, **callbacks):
            for index, target in enumerate(targets):
                callbacks["on_col_start"](target, index, len(targets))
                timeline.append(("route_column", target))
                measurement.callback([0, 1e-12, 1e9, 0])
                callbacks["on_col_complete"](target, index, len(targets))
        runner.measure_rows.side_effect = rows
        runner.measure_col.side_effect = columns
        module = SimpleNamespace(CV_sw=Mock(return_value=runner))
        classes = (Mock(), Mock(return_value=measurement), Mock(), Mock(return_value=lcr))
        transport = fake_transport()
        with patch.dict(sys.modules, {"lgad_web.transport": transport}), \
             patch.object(hardware, "_hardware_session", return_value=nullcontext()) as session, \
             patch.object(hardware.importlib, "import_module", return_value=module), \
             patch.object(hardware, "_safe_measurement_classes", return_value=classes):
            hardware.run_measurement(config, threading.Event(), lambda event, payload: events.append((event, payload)))
        session.assert_called_once_with()
        return runner, timeline, events

    def test_only_o_p_and_all_columns_are_routed_with_resume_progress_18(self):
        targets = list(range(14, 32))
        runner, timeline, events = self.run_fake(targets)
        self.assertEqual(runner.measure_rows.call_args.args[0], [14, 15])
        self.assertEqual(runner.measure_col.call_args.args[0], list(range(16)))
        starts = [payload for name, payload in events if name == "target_started"]
        self.assertEqual([p["screening_target"] for p in starts], targets)
        self.assertEqual([p["index"] for p in starts], list(range(18)))
        self.assertEqual({p["total"] for p in starts}, {18})
        self.assertEqual([p["target"] for p in starts], [14, 15] + list(range(16)))
        for index, entry in enumerate(timeline):
            if entry == "matrix_connect" or isinstance(entry, tuple):
                self.assertEqual(timeline[index-1], "verified_off")

    def test_column_only_resume_never_passes_empty_rows_to_legacy_all_rows_default(self):
        runner, _, events = self.run_fake([16, 31])
        runner.measure_rows.assert_not_called()
        self.assertEqual(runner.measure_col.call_args.args[0], [0, 15])
        starts = [p for name, p in events if name == "target_started"]
        self.assertEqual([p["index"] for p in starts], [0, 1])
        self.assertEqual({p["total"] for p in starts}, {2})


if __name__ == "__main__":
    unittest.main()
