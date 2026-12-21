"""Offline acquisition/export tests; no physical instrument connection."""
import csv
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import PropertyMock, patch

from lgad_web.analysis import AnalysisService
from lgad_web.engine import RunManager
from lgad_web.server import LocalServer


def settings(**overrides):
    values = {"sweep_profile": "manual", "kind": "CV", "cv_acquisition": "stability", "targets": [0],
              "cv_hold_voltages": [-40, -50, -60], "cv_hold_readings": 2,
              "cv_average_samples": 5, "current_compliance": 25e-6}
    values.update(overrides)
    return values


class CVStabilityIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.manager = RunManager(self.root / "runs", simulation_delay=0)
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.manager.shutdown)

    def wait(self):
        self.manager.thread.join(4)
        self.assertFalse(self.manager.thread.is_alive())
        return self.manager.snapshot()

    def rows(self, run_id, name="points.csv"):
        with self.manager.result_file(run_id, name).open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_fixed_hold_profiles_persist_every_raw_reading_and_summary(self):
        with patch("lgad_web.hardware.run_measurement") as hardware:
            self.manager.start(settings())
            state = self.wait()
        hardware.assert_not_called()
        self.assertEqual(state["status"], "completed", state["error"])
        self.assertEqual((state["point_count"], state["total_points"], state["cv_reading_count"]), (24, 24, 48))
        points = self.rows(state["run_id"])
        raw = self.rows(state["run_id"], "readings.csv")
        self.assertEqual(len(points), 24)
        self.assertEqual(len(raw), 48)
        for voltage in (-40, -50, -60):
            selected = [r for r in points if float(r["voltage"]) == voltage]
            self.assertEqual([r["profile"] for r in selected], [p for p in ("baseline", "slow", "settled", "averaged") for _ in range(2)])
            self.assertEqual([int(r["samples"]) for r in selected], [1] * 6 + [5, 5])
        for point in points:
            group = [r for r in raw if r["block_index"] == point["block_index"] and r["sample_index"] == point["sample_index"]]
            self.assertEqual(len(group), int(point["samples"]))
            self.assertAlmostEqual(float(point["capacitance"]), sum(float(r["capacitance"]) for r in group) / len(group))
            if len(group) == 1:
                self.assertEqual(point["capacitance_std"], "")
            else:
                self.assertGreater(float(point["capacitance_std"]), 0)
        self.assertTrue(all(r["valid"] == "True" and r["simulation"] == "True" and r["calibration_status"] == "unverified" for r in raw))
        meta = json.loads(self.manager.result_file(state["run_id"], "meta.json").read_text())
        self.assertEqual((meta["cv_acquisition"], meta["cv_reading_count"]), ("stability", 48))
        listed = AnalysisService(self.manager.data_dir, legacy_root=self.root / "no-legacy").list_sessions()
        self.assertEqual(listed["sessions"], [])
        self.assertTrue(any("fixed-bias" in warning for warning in listed["warnings"]))

    def test_regular_cv_sweep_preserves_averaged_and_raw_data_without_entering_stability_mode(self):
        self.manager.start(settings(cv_acquisition="sweep", end_voltage=-1, voltage_step=1,
                                    iterations=5, lcr_speed="SLOW", settle_time=.5))
        state = self.wait()
        self.assertEqual((state["status"], state["point_count"], state["cv_reading_count"]), ("completed", 2, 10))
        points = self.rows(state["run_id"])
        self.assertTrue(all(p["profile"] == "sweep" and p["samples"] == "5" and p["lcr_speed"] == "SLOW" for p in points))
        listed = AnalysisService(self.manager.data_dir, legacy_root=self.root / "no-legacy").list_sessions()
        self.assertEqual(len(listed["sessions"]), 1)

    def test_stop_inside_average_preserves_raw_attempts_without_a_fake_complete_point(self):
        def partial(config, stop, emit):
            emit("target_started", {"target": 0, "index": 0, "total": 1})
            for index in range(2):
                emit("cv_reading", {"target": 0, "voltage": -40., "valid": index == 1,
                     "profile": "averaged", "sample_index": 1, "reading_index": 1,
                     "attempt_index": index + 1, "elapsed_time": .25 * (index + 1),
                     "capacitance": -2e-12 if index else None, "resistance": 1e6 if index else None,
                     "raw_response": "-2e-12,1e6" if index else "OVERLOAD", "error": None if index else "Invalid reading"})
            stop.set()
        self.manager.hardware_enabled = True
        with patch.object(RunManager, "engine_available", new_callable=PropertyMock, return_value=True), \
             patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.hardware.run_measurement", side_effect=partial):
            self.manager.start(settings(mode="hardware"))
            state = self.wait()
        self.assertEqual((state["status"], state["point_count"], state["cv_reading_count"]), ("stopped", 0, 2))
        self.assertEqual(self.rows(state["run_id"]), [])
        raw = self.rows(state["run_id"], "readings.csv")
        self.assertEqual([r["valid"] for r in raw], ["False", "True"])
        self.assertLess(float(raw[1]["capacitance"]), 0)
        self.assertEqual(raw[0]["raw_response"], "OVERLOAD")

    def test_failed_batch_keeps_raw_attempts_and_failed_run_metadata(self):
        def failed(config, stop, emit):
            emit("cv_reading", {"target": 0, "voltage": -40., "valid": False,
                 "elapsed_time": .1, "raw_response": "nan,nan", "error": "Invalid reading"})
            raise RuntimeError("No valid reading after retry limit")
        self.manager.hardware_enabled = True
        with patch.object(RunManager, "engine_available", new_callable=PropertyMock, return_value=True), \
             patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.hardware.run_measurement", side_effect=failed):
            self.manager.start(settings(mode="hardware"))
            state = self.wait()
        self.assertEqual((state["status"], state["cv_reading_count"]), ("failed", 1))
        self.assertIn("No valid reading", state["error"])
        self.assertEqual(len(self.rows(state["run_id"], "readings.csv")), 1)


class CVStabilityAPITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.manager = RunManager(Path(self.temporary.name) / "runs", simulation_delay=0)
        self.server = LocalServer(("127.0.0.1", 0), self.manager)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.manager.shutdown)

    def request(self, method, path, payload=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        headers = {"Content-Type": "application/json", "X-LGAD-Token": self.server.csrf_token}
        connection.request(method, path, None if payload is None else json.dumps(payload), headers)
        response = connection.getresponse()
        result = response.status, response.read(), dict(response.getheaders())
        connection.close()
        return result

    def test_plan_count_and_raw_csv_download_have_the_same_acquisition_contract(self):
        status, body, _ = self.request("POST", "/api/plan", settings())
        self.assertEqual(status, 200)
        plan = json.loads(body)
        self.assertEqual((plan["point_count"], plan["sample_count"]), (24, 48))
        self.assertEqual([p["profile"] for p in plan["profiles"]], ["baseline", "slow", "settled", "averaged"])
        status, _, _ = self.request("POST", "/api/start", settings())
        self.assertEqual(status, 202)
        self.manager.thread.join(4)
        run_id = self.manager.snapshot()["run_id"]
        status, raw, headers = self.request("GET", f"/api/results/{run_id}/readings")
        self.assertEqual(status, 200)
        self.assertIn("_readings.csv", headers["Content-Disposition"])
        self.assertIn("capacitance", raw.decode("utf-8-sig").splitlines()[0])
        self.assertEqual(len(raw.decode("utf-8-sig").splitlines()), 49)
        status, _, _ = self.request("GET", f"/api/results/{run_id}/readings.csv/../../meta")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
