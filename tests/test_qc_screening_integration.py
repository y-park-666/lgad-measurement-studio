"""Shared plans, durable group routing and read-only API checks, without hardware."""
import csv
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from lgad_web.config import normalize_config, voltage_plan
from lgad_web.engine import RunManager
from lgad_web.server import LocalServer
from lgad_web.sweep import acquisition_schedule


class QCScreeningIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.manager = RunManager(Path(self.temporary.name) / "runs", simulation_delay=0)
        self.server = LocalServer(("127.0.0.1", 0), self.manager)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()

    def tearDown(self):
        self.server.shutdown()
        self.worker.join(2)
        self.server.server_close()
        self.manager.shutdown()
        self.temporary.cleanup()

    def request(self, method, path, payload=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"X-LGAD-Token": self.server.csrf_token, "Content-Type": "application/json"}
        connection.request(method, path, None if payload is None else json.dumps(payload), headers)
        response = connection.getresponse()
        status, raw = response.status, response.read()
        connection.close()
        return status, json.loads(raw)

    def run_simulation(self, payload):
        with patch("lgad_web.hardware.run_measurement") as matrix, patch("lgad_web.single_pad.run_measurement") as single:
            self.manager.start(payload)
            self.manager.thread.join(4)
        matrix.assert_not_called()
        single.assert_not_called()
        self.assertFalse(self.manager.thread.is_alive())
        state = self.manager.snapshot()
        self.assertEqual(state["status"], "completed", state["error"])
        with self.manager.result_file(state["run_id"]).open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        return state, rows

    def test_qc_preview_simulation_and_export_use_the_same_schedule(self):
        for system, kind in (("matrix", "IV"), ("matrix", "CV"), ("single_pad", "IV"), ("single_pad", "CV")):
            with self.subTest(system=system, kind=kind):
                payload = {"measurement_system": system, "kind": kind,
                           "qc_ugl": 12, "qc_ufd": 15, "qc_ubd": 70,
                           "current_compliance": 25e-6, "return_sweep": True}
                code, plan = self.request("POST", "/api/plan", payload)
                self.assertEqual(code, 200, plan)
                config = normalize_config(payload)
                self.assertEqual(config["sweep_profile"], "qc")
                self.assertEqual(config["frequency"], 10000)
                self.assertEqual(plan["schedule"], acquisition_schedule(config))
                self.assertEqual(plan["points"], voltage_plan(config))
                state, rows = self.run_simulation(payload)
                self.assertEqual([float(row["voltage"]) for row in rows], plan["points"])
                self.assertEqual([row["segment"] for row in rows], [s["segment"] for s in plan["schedule"]])
                self.assertEqual([float(row["settle_time"]) for row in rows], [s["settle_time"] for s in plan["schedule"]])
                self.assertTrue(all(float(row["read_completed_at"]) >= float(row["voltage_commanded_at"]) for row in rows))
                meta = json.loads(self.manager.result_file(state["run_id"], "meta.json").read_text())
                self.assertEqual(meta["schedule"], plan["schedule"])
                self.assertIn("qc_reference", meta)
                if system == "matrix" and kind == "CV":
                    with self.manager.result_file(state["run_id"], "readings.csv").open(encoding="utf-8-sig", newline="") as stream:
                        raw = list(csv.DictReader(stream))
                    self.assertEqual([r["segment"] for r in raw], [p["segment"] for p in plan["schedule"]])
                    self.assertTrue(all(float(r["read_completed_at"]) >= float(r["read_started_at"]) >= float(r["voltage_commanded_at"]) for r in raw))

    def test_one_run_keeps_all_32_groups_and_reports_full_csv_not_live_last_group(self):
        state, rows = self.run_simulation({"sweep_profile": "manual", "selection_mode": "screening", "targets": list(range(32)),
                                           "screening_current_channel": "pau", "end_voltage": -2})
        self.assertEqual(state["completed_targets"], list(range(32)))
        self.assertEqual(state["point_count"], 96)
        self.assertEqual(len({(r["selection_mode"], r["target"]) for r in rows}), 32)
        self.assertEqual({r["selection_mode"] for r in rows}, {"row", "column"})
        self.assertEqual({int(r["screening_target"]) for r in rows}, set(range(32)))
        code, report = self.request("GET", f"/api/screening/{state['run_id']}?voltage=-2")
        self.assertEqual(code, 200, report)
        self.assertEqual(report["individual_pad_measurements"], 0)
        self.assertTrue(all(group["value"] is not None for group in report["rows"] + report["columns"]))
        self.assertTrue(report["simulation"])

    def test_cv_screening_routes_raw_readings_and_summary_to_same_groups(self):
        state, rows = self.run_simulation({"sweep_profile": "manual", "kind": "CV", "selection_mode": "screening", "targets": list(range(32)),
                                           "end_voltage": -1, "iterations": 2})
        with self.manager.result_file(state["run_id"], "readings.csv").open(encoding="utf-8-sig", newline="") as stream:
            raw = list(csv.DictReader(stream))
        self.assertEqual(len(raw), 128)
        self.assertEqual(len(rows), 64)
        self.assertEqual({(r["selection_mode"], r["target"], r["screening_target"]) for r in raw},
                         {(r["selection_mode"], r["target"], r["screening_target"]) for r in rows})

    def test_screening_endpoint_rejects_path_traversal_and_nonfinite_bias(self):
        state, _ = self.run_simulation({"sweep_profile": "manual", "selection_mode": "screening", "targets": list(range(32)),
                                         "screening_current_channel": "pau", "end_voltage": 0})
        for path in ("/api/screening/..%2F..%2Fetc", f"/api/screening/{state['run_id']}?voltage=nan"):
            self.assertEqual(self.request("GET", path)[0], 404)
