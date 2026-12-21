"""Single-pad plans, HTTP workflow and durable results without instrument I/O."""
import csv
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import PropertyMock, patch

from lgad_web.analysis import AnalysisService
from lgad_web.config import normalize_config, voltage_plan
from lgad_web.engine import BusyError, CSV_FIELDS, RunManager
from lgad_web.server import LocalServer
from lgad_web.single_pad import ComplianceStop


def single_settings(**overrides):
    settings = {
        "sweep_profile": "manual",
        "measurement_system": "single_pad",
        "selection_mode": "single",
        "targets": [0],
        "sensor_name": "SINGLE_TEST",
        "pad_name": "1",
        "campaign": "LGADtest",
        "start_voltage": 0,
        "end_voltage": -2,
        "voltage_step": 1,
        "current_compliance": 100e-6,
        "iterations": 1,
        "coarse_enabled": False,
        "settle_time": 0.5,
        "startup_delay": 10,
        "integration_nplc": 1,
        "stop_on_compliance": True,
    }
    settings.update(overrides)
    return settings


class SinglePadPlanTests(unittest.TestCase):
    def test_tk_default_coarse_profile_has_the_same_66_points(self):
        config = normalize_config(single_settings(
            end_voltage=-250, voltage_step=2, coarse_enabled=True,
            coarse_start=-50, coarse_end=-200, coarse_step=10,
        ))
        expected = list(range(0, -50, -2)) + list(range(-50, -201, -10)) + list(range(-202, -251, -2))
        self.assertEqual(voltage_plan(config), expected)
        self.assertEqual(len(expected), 66)
        self.assertEqual(len(set(expected)), 66)

    def test_coarse_plans_support_positive_increasing_and_mixed_sign_sweeps(self):
        cases = (
            (0, 20, 4, 16, [0, 2, 4, 10, 16, 18, 20]),
            (20, 0, 16, 4, [20, 18, 16, 10, 4, 2, 0]),
            (-20, 0, -16, -4, [-20, -18, -16, -10, -4, -2, 0]),
            (0, -20, -4, -16, [0, -2, -4, -10, -16, -18, -20]),
            (-10, 10, -6, 6, [-10, -8, -6, 0, 6, 8, 10]),
            (10, -10, 6, -6, [10, 8, 6, 0, -6, -8, -10]),
        )
        for start, end, first, last, expected in cases:
            with self.subTest(start=start, end=end):
                config = normalize_config(single_settings(
                    start_voltage=start, end_voltage=end, voltage_step=2,
                    coarse_enabled=True, coarse_start=first, coarse_end=last,
                    coarse_step=6,
                ))
                self.assertEqual(voltage_plan(config), expected)

    def test_single_pad_cannot_select_matrix_channels_or_unsafe_identifiers(self):
        invalid = (
            {"targets": [1]}, {"targets": [0, 1]}, {"targets": [False]},
            {"selection_mode": "row"}, {"selection_mode": "channel"},
            {"campaign": ""}, {"campaign": "../campaign"},
            {"campaign": "parent/child"}, {"campaign": "bad\x00name"},
            {"pad_name": ".."}, {"pad_name": "parent\\child"},
            {"iterations": True}, {"iterations": 0}, {"iterations": 1.5},
            {"current_compliance": 301e-6},
        )
        for overrides in invalid:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                normalize_config(single_settings(**overrides))

    def test_cv_requires_external_pau_and_rejects_iv_coarse_regions(self):
        for overrides in ({"pau_enabled": False}, {"coarse_enabled": True}, {"end_voltage": 1}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                normalize_config(single_settings(kind="CV", current_compliance=25e-6, **overrides))

    def test_iteration_budget_is_checked_before_creating_a_run(self):
        with self.assertRaisesRegex(ValueError, "1,000,000"):
            normalize_config(single_settings(end_voltage=-1000, voltage_step=0.1, iterations=100))


class SinglePadEngineTests(unittest.TestCase):
    def setUp(self):
        availability = patch.object(RunManager, "engine_available", new_callable=PropertyMock, return_value=True)
        availability.start()
        self.addCleanup(availability.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.manager = RunManager(Path(self.directory.name) / "runs", simulation_delay=0)
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.manager.shutdown)

    def wait(self):
        self.manager.thread.join(3)
        self.assertFalse(self.manager.thread.is_alive(), "Acquisition worker did not finish")
        return self.manager.snapshot()

    def rows(self, run_id):
        with self.manager.result_file(run_id).open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_iv_and_cv_simulation_preserve_pad_metadata_and_recorded_samples(self):
        with patch("lgad_web.single_pad.run_measurement") as single_hardware, patch("lgad_web.hardware.run_measurement") as matrix_hardware:
            for kind in ("IV", "CV"):
                with self.subTest(kind=kind):
                    self.manager.start(single_settings(
                        kind=kind, pad_name="GR", campaign="QAQC", iterations=3,
                        current_compliance=25e-6 if kind == "CV" else 100e-6,
                    ))
                    state = self.wait()
                    self.assertEqual(state["status"], "completed")
                    self.assertEqual(state["completed_targets"], [0])
                    self.assertEqual(state["point_count"], 3)
                    self.assertEqual(state["measurement_system"], "single_pad")
                    rows = self.rows(state["run_id"])
                    self.assertEqual([float(row["voltage"]) for row in rows], [0, -1, -2])
                    for row in rows:
                        self.assertEqual(row["pad_name"], "GR")
                        self.assertEqual(row["campaign"], "QAQC")
                        self.assertEqual(row["samples"], "3")
                        self.assertEqual(row["simulation"], "True")
                        self.assertEqual(row["selection_mode"], "single")
                        self.assertEqual(row["measurement_system"], "single_pad")
                        if kind == "IV":
                            self.assertEqual(float(row["voltage_measured"]), float(row["voltage"]))
                            self.assertEqual(row["capacitance"], "")
                            self.assertNotEqual(row["current_smu"], "")
                        else:
                            self.assertEqual(row["current_smu"], "")
                            self.assertGreater(float(row["capacitance"]), 0)
                    meta = json.loads(self.manager.result_file(state["run_id"], "meta.json").read_text())
                    self.assertEqual(meta["measurement_system"], "single_pad")
                    self.assertEqual(meta["pad_name"], "GR")
                    self.assertEqual(meta["campaign"], "QAQC")
                    self.assertEqual(meta["config"]["iterations"], 3)
                    self.assertEqual(meta["config"]["settle_time"], 0.5)
                    self.assertEqual(meta["config"]["integration_nplc"], 1)
                    self.assertIsNone(meta["error"])
            single_hardware.assert_not_called()
            matrix_hardware.assert_not_called()

    def test_single_simulation_uses_one_channel_scale_and_preserves_matrix_csv(self):
        self.manager.start({"sweep_profile": "manual", "end_voltage": -2, "targets": [0]})
        matrix_state = self.wait()
        matrix_rows = self.rows(matrix_state["run_id"])
        self.assertEqual(tuple(matrix_rows[0]), CSV_FIELDS)
        self.manager.start(single_settings())
        single_state = self.wait()
        single_rows = self.rows(single_state["run_id"])
        for single, matrix in zip(single_rows, matrix_rows):
            self.assertEqual(float(single["current_smu"]), float(matrix["current_smu"]))
            self.assertEqual(float(single["current_pau"]), float(matrix["current_pau"]))

    def test_hardware_compliance_completes_with_last_point_and_measured_voltage(self):
        self.manager.hardware_enabled = True

        def fake_single(config, stop_event, emit):
            self.assertEqual(config["measurement_system"], "single_pad")
            emit("target_started", {"target": 0, "index": 0, "total": 1})
            for commanded, measured, current in ((0, 0.013, 1e-9), (-1, -0.98, -96e-6)):
                emit("point", {"target": 0, "voltage": commanded, "voltage_measured": measured,
                               "current_smu": current, "current_pau": current / 2, "samples": 2})
            raise ComplianceStop("SMU current reached 95% of the 100 µA limit")

        with patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.single_pad.run_measurement", side_effect=fake_single) as single_hardware, \
             patch("lgad_web.hardware.run_measurement") as matrix_hardware:
            self.manager.start(single_settings(mode="hardware", iterations=2))
            state = self.wait()
        single_hardware.assert_called_once()
        matrix_hardware.assert_not_called()
        self.assertEqual(state["status"], "completed")
        self.assertFalse(state["busy"])
        self.assertIsNone(state["error"])
        self.assertIn("95%", state["stop_reason"])
        self.assertEqual(state["completed_targets"], [])
        self.assertEqual(state["total_points"], 3)
        finish = state["logs"][-1]
        self.assertEqual(finish["level"], "info")
        self.assertIn("current limit", finish["message"].lower())
        self.assertIn("95%", finish["message"])
        rows = self.rows(state["run_id"])
        self.assertEqual([float(row["voltage"]) for row in rows], [0, -1])
        self.assertEqual([float(row["voltage_measured"]) for row in rows], [0.013, -0.98])
        self.assertTrue(all(row["samples"] == "2" and row["simulation"] == "False" for row in rows))
        meta = json.loads(self.manager.result_file(state["run_id"], "meta.json").read_text())
        self.assertEqual(meta["status"], "completed")
        self.assertEqual(meta["stop_reason"], state["stop_reason"])
        self.assertEqual(meta["point_count"], 2)
        self.assertIsNone(meta["error"])
        self.assertEqual(state["history"][0], meta)

    def test_hardware_compliance_fails_if_result_recorder_cannot_close(self):
        self.manager.hardware_enabled = True

        def fake_single(config, stop_event, emit):
            emit("point", {"target": 0, "voltage": 0, "voltage_measured": 0,
                           "current_smu": 96e-6, "samples": 1})
            raise ComplianceStop("SMU current reached 95% of the 100 µA limit")

        close_recorders = self.manager._close_recorders

        def close_with_error():
            had_points_file = self.manager._point_file is not None
            errors = close_recorders()
            return [*errors, "result flush failed"] if had_points_file else errors

        with patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.single_pad.run_measurement", side_effect=fake_single), \
             patch.object(self.manager, "_close_recorders", side_effect=close_with_error):
            self.manager.start(single_settings(mode="hardware"))
            state = self.wait()
        self.assertEqual(state["status"], "failed")
        self.assertFalse(state["busy"])
        self.assertIn("result flush failed", state["error"])
        self.assertIn("95%", state["stop_reason"])
        self.assertEqual(len(self.rows(state["run_id"])), 1)
        meta = json.loads(self.manager.result_file(state["run_id"], "meta.json").read_text())
        self.assertEqual(meta["status"], "failed")

    def test_hardware_failure_preserves_preceding_points(self):
        self.manager.hardware_enabled = True

        def failing_single(config, stop_event, emit):
            emit("target_started", {"target": 0, "index": 0, "total": 1})
            emit("point", {"target": 0, "voltage": 0, "voltage_measured": 0.01,
                           "current_smu": 1e-9, "current_pau": 0.5e-9, "samples": 1})
            raise RuntimeError("PAU communication failed")

        with patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.single_pad.run_measurement", side_effect=failing_single):
            self.manager.start(single_settings(mode="hardware"))
            state = self.wait()
        self.assertEqual(state["status"], "failed")
        self.assertIn("PAU communication failed", state["error"])
        self.assertEqual(len(self.rows(state["run_id"])), 1)
        self.assertEqual(state["point_count"], 1)
        self.assertFalse(state["busy"])

    def test_saved_single_iv_analysis_uses_measured_voltage_and_pad_identity(self):
        self.manager.hardware_enabled = True

        def fake_single(config, stop_event, emit):
            emit("target_started", {"target": 0, "index": 0, "total": 1})
            for command, measured, current in ((0, 0, 0), (-100, -90, -1e-6), (-200, -180, -3e-6)):
                emit("point", {"target": 0, "voltage": command, "voltage_measured": measured,
                               "current_smu": current, "current_pau": current / 2, "samples": 2})
            emit("target_completed", {"target": 0, "index": 0, "total": 1})

        with patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.single_pad.run_measurement", side_effect=fake_single) as hardware:
            self.manager.start(single_settings(mode="hardware", end_voltage=-200, voltage_step=100,
                                               pad_name="GR", campaign="QAQC", iterations=2))
            state = self.wait()
            self.assertEqual(state["status"], "completed")
            service = AnalysisService(self.manager.data_dir, Path(self.directory.name) / "legacy")
            session = service.list_sessions()["sessions"][0]
            self.assertEqual(session["measurement_system"], "single_pad")
            self.assertEqual((session["pad_name"], session["campaign"]), ("GR", "QAQC"))
            result = service.analyze({"session_id": session["id"], "reference_voltage": 135})
            trace = result["traces"][0]
            self.assertEqual(trace["label"], "Pad GR")
            self.assertEqual(trace["selection_mode"], "single")
            self.assertIsNone(trace["row"])
            self.assertIsNone(trace["column"])
            self.assertEqual(trace["voltage_source"], "measured")
            self.assertTrue(trace["readback_available"])
            self.assertEqual([p["voltage"] for p in trace["points"]], [0, 90, 180])
            self.assertAlmostEqual(trace["metrics"]["current_at_reference"], 2e-6)
            self.assertEqual(result["map"]["mode"], "single")
            self.assertIsNone(result["summary"]["coverage"])
            self.assertFalse(any("unsupported columns" in warning for warning in trace["warnings"]))
            commanded = service.analyze({"session_id": session["id"], "reference_voltage": 135,
                                         "voltage_axis": "command"})["traces"][0]
            self.assertEqual([p["voltage"] for p in commanded["points"]], [0, 100, 200])
            self.assertAlmostEqual(commanded["metrics"]["current_at_reference"], 1.7e-6)
            hardware.assert_called_once()

    def test_saved_single_cv_source_voltage_is_never_terminal_voltage_readback(self):
        self.manager.hardware_enabled = True

        def fake_single(config, stop_event, emit):
            emit("target_started", {"target": 0, "index": 0, "total": 1})
            for command, source, capacitance in ((0, 0, 4e-12), (-100, -95, 3e-12), (-200, -190, 2e-12)):
                emit("point", {"target": 0, "voltage": command, "voltage_measured": None,
                               "voltage_source": source, "current_pau": -1e-9,
                               "capacitance": capacitance, "resistance": 2e9, "samples": 3})
            emit("target_completed", {"target": 0, "index": 0, "total": 1})

        with patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.single_pad.run_measurement", side_effect=fake_single) as hardware:
            self.manager.start(single_settings(kind="CV", mode="hardware", end_voltage=-200,
                                               voltage_step=100, current_compliance=25e-6,
                                               pad_name="2", campaign="CV_QA", iterations=3))
            state = self.wait()
            self.assertEqual(state["status"], "completed")
            service = AnalysisService(self.manager.data_dir, Path(self.directory.name) / "legacy")
            session = service.list_sessions()["sessions"][0]
            result = service.analyze({"session_id": session["id"], "reference_voltage": 150})
            trace = result["traces"][0]
            self.assertEqual(trace["label"], "Pad 2")
            self.assertEqual(trace["voltage_source"], "command")
            self.assertFalse(trace["readback_available"])
            self.assertFalse(result["summary"]["readback_available"])
            self.assertEqual([p["voltage"] for p in trace["points"]], [0, 100, 200])
            self.assertEqual([p["voltage_source"] for p in trace["points"]], [0, -95, -190])
            self.assertTrue(all(p["voltage_measured"] is None for p in trace["points"]))
            self.assertIsNone(trace["metrics"]["tracking_error_max"])
            self.assertAlmostEqual(trace["metrics"]["capacitance_at_reference"], 2.5e-12)
            self.assertFalse(any("unsupported columns" in warning for warning in trace["warnings"]))
            self.assertTrue(any("readback is absent" in warning for warning in trace["warnings"]))
            hardware.assert_called_once()

    def test_single_and_matrix_runs_share_exclusive_ownership(self):
        self.manager.hardware_enabled = True
        for active in ("single_pad", "matrix"):
            entered, release = threading.Event(), threading.Event()

            def held_run(config, stop_event, emit):
                entered.set()
                if not release.wait(2):
                    raise RuntimeError("Test acquisition was not released")

            with self.subTest(active=active), \
                 patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
                 patch("lgad_web.single_pad.run_measurement", side_effect=held_run), \
                 patch("lgad_web.hardware.run_measurement", side_effect=held_run):
                settings = single_settings(mode="hardware") if active == "single_pad" else {"sweep_profile": "manual", "mode": "hardware", "end_voltage": -2}
                self.manager.start(settings)
                try:
                    self.assertTrue(entered.wait(1))
                    for competing in (single_settings(), {"sweep_profile": "manual", "end_voltage": -2}):
                        with self.assertRaises(BusyError):
                            self.manager.start(competing)
                    with self.assertRaises(BusyError):
                        self.manager.auxiliary("matrix", {"action": "reset"})
                    with self.assertRaises(BusyError):
                        self.manager.auxiliary("discover", {"instrument": "smu"})
                finally:
                    release.set()
                    self.wait()


class SinglePadApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.manager = RunManager(Path(self.directory.name) / "runs", simulation_delay=0)
        self.server = LocalServer(("127.0.0.1", 0), self.manager)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port
        self.token = self.server.csrf_token

    def tearDown(self):
        self.manager.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.directory.cleanup()

    def request(self, method, path, payload=None, token=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {}
        body = None
        if payload is not None:
            body = json.dumps(payload)
            headers = {"Content-Type": "application/json", "X-LGAD-Token": self.token if token is None else token}
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        content = response.read()
        status = response.status
        connection.close()
        return status, content

    def test_plan_preview_never_opens_hardware_and_matches_acquisition_exactly(self):
        settings = single_settings(end_voltage=-250, voltage_step=2, coarse_enabled=True,
                                   coarse_start=-50, coarse_end=-200, coarse_step=10, iterations=3)
        with patch("lgad_web.hardware.run_measurement") as matrix_hardware, \
             patch("lgad_web.single_pad.run_measurement") as single_hardware, \
             patch.object(self.manager, "start", wraps=self.manager.start) as start:
            status, content = self.request("POST", "/api/plan", settings)
            self.assertEqual(status, 200)
            preview = json.loads(content)
            self.assertEqual(preview["point_count"], 66)
            self.assertEqual(preview["sample_count"], 198)
            self.assertEqual(preview["points"], voltage_plan(preview["config"]))
            start.assert_not_called()
            self.assertEqual(list(self.manager.data_dir.iterdir()), [])
            self.assertFalse(self.manager.snapshot()["busy"])
            status, content = self.request("POST", "/api/start", settings)
            self.assertEqual(status, 202)
            self.manager.thread.join(3)
            self.assertFalse(self.manager.thread.is_alive())
            state = self.manager.snapshot()
            self.assertEqual(state["status"], "completed")
            with self.manager.result_file(state["run_id"]).open(encoding="utf-8-sig") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual([float(row["voltage"]) for row in rows], preview["points"])
            matrix_hardware.assert_not_called()
            single_hardware.assert_not_called()

    def test_plan_api_validates_before_acquisition_and_requires_csrf(self):
        for payload, token, expected in (
            (single_settings(), "invalid-token", 403),
            (single_settings(campaign="../outside"), None, 400),
            (single_settings(targets=[3]), None, 400),
        ):
            with self.subTest(expected=expected):
                status, content = self.request("POST", "/api/plan", payload, token=token)
                self.assertEqual(status, expected)
                self.assertIn("error", json.loads(content))
        self.assertIsNone(self.manager.thread)
        self.assertEqual(list(self.manager.data_dir.iterdir()), [])

    def test_single_pad_route_uses_existing_static_server(self):
        status, content = self.request("GET", "/single-pad")
        self.assertEqual(status, 200)
        self.assertIn(b"Single Pad", content)
        self.assertIn(b"single-pad.js", content)


if __name__ == "__main__":
    unittest.main()
