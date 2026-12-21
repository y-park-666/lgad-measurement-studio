"""Resume keeps immutable source data and measures only remaining groups offline."""
import csv
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from lgad_web.config import normalize_config
from lgad_web.engine import CV_CSV_FIELDS, CV_READING_FIELDS, RunManager
from lgad_web.resume import prepare_resume
from lgad_web.server import LocalServer


class ResumeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.manager = RunManager(self.root, simulation_delay=0)
        self.parent_id = "20261201-000000-abcd"
        self.parent = self.root / self.parent_id
        self.parent.mkdir()
        self.config = normalize_config({"sweep_profile": "manual", "kind": "CV", "mode": "simulation",
                                        "selection_mode": "screening", "targets": list(range(32)),
                                        "end_voltage": -1, "voltage_step": 1, "frequency": 10000})
        meta = {"id": self.parent_id, "status": "failed", "kind": "CV", "mode": "simulation",
                "point_count": 28, "completed_count": 13, "config": self.config,
                "created_at": "2026-12-01T00:00:00+09:00"}
        (self.parent / "meta.json").write_text(json.dumps(meta))
        with (self.parent / "points.csv").open("w", newline="", encoding="utf-8-sig") as points, \
             (self.parent / "readings.csv").open("w", newline="", encoding="utf-8-sig") as readings:
            pw, rw = csv.DictWriter(points, CV_CSV_FIELDS), csv.DictWriter(readings, CV_READING_FIELDS)
            pw.writeheader(); rw.writeheader()
            for target in range(14):
                for position, voltage in enumerate((0, -1)):
                    common = {"time": "2026-12-01T00:00:00+09:00", "kind": "CV", "simulation": True,
                              "selection_mode": "row", "target": target, "screening_target": target,
                              "voltage": voltage, "voltage_source": voltage,
                              "capacitance": -2e-12, "resistance": 1e8, "sample_index": position + 1,
                              "profile": "sweep", "lcr_speed": "MED", "settle_time": .5,
                              "calibration_status": "unverified"}
                    pw.writerow({**common, "samples": 1})
                    rw.writerow({**common, "valid": True, "reading_index": 1, "attempt_index": 1})
        (self.parent / "events.jsonl").write_text("\n".join(json.dumps({"message": f"Row {chr(65+n)} acquisition completed"}) for n in range(13)))
        self.hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.parent.iterdir()}

    def tearDown(self):
        self.manager.shutdown()
        self.temporary.cleanup()

    def rows(self, run_id):
        with self.manager.result_file(run_id).open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def save_pixel_parent(self, *, targets=(0, 7, 31, 255), acquired=(0, 7), partial=31):
        self.config = normalize_config({"sweep_profile": "manual", "kind": "CV", "mode": "simulation",
                                        "selection_mode": "channel", "targets": list(targets),
                                        "end_voltage": -1, "voltage_step": 1, "frequency": 10000})
        meta = {"id": self.parent_id, "status": "failed", "kind": "CV", "mode": "simulation",
                "selection_mode": "channel", "point_count": len(acquired) * 2 + (partial is not None),
                "completed_count": len(acquired), "config": self.config,
                "created_at": "2026-12-01T00:00:00+09:00"}
        (self.parent / "meta.json").write_text(json.dumps(meta))
        with (self.parent / "points.csv").open("w", newline="", encoding="utf-8-sig") as points, \
             (self.parent / "readings.csv").open("w", newline="", encoding="utf-8-sig") as readings:
            pw, rw = csv.DictWriter(points, CV_CSV_FIELDS), csv.DictWriter(readings, CV_READING_FIELDS)
            pw.writeheader(); rw.writeheader()
            for target in list(acquired) + ([partial] if partial is not None else []):
                for position, voltage in enumerate((0,) if target == partial else (0, -1)):
                    common = {"kind": "CV", "simulation": True, "selection_mode": "channel", "target": target,
                              "voltage": voltage, "voltage_source": voltage, "capacitance": -2e-12,
                              "resistance": 1e8, "sample_index": position + 1, "profile": "sweep",
                              "lcr_speed": "MED", "settle_time": .5, "calibration_status": "unverified"}
                    pw.writerow({**common, "samples": 1})
                    if target == acquired[0] and position == 0:
                        rw.writerow({**common, "valid": False, "reading_index": 1, "attempt_index": 1,
                                     "raw_response": "O/R,O/R", "capacitance": "", "resistance": ""})
                    rw.writerow({**common, "valid": True, "reading_index": 1, "attempt_index": 2 if target == acquired[0] and position == 0 else 1})
        (self.parent / "events.jsonl").write_text("\n".join(json.dumps({
            "message": f"Channel {chr(65 + target // 16)}{target % 16:02d} acquisition completed"}) for target in acquired))
        self.hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.parent.iterdir()}

    def test_pixel_resume_copies_exact_source_and_only_measures_remaining_native_targets(self):
        self.save_pixel_parent()
        with patch("lgad_web.hardware.run_measurement") as hardware:
            self.manager.resume(self.parent_id)
            self.manager.thread.join(4)
        hardware.assert_not_called()
        state = self.manager.snapshot()
        self.assertEqual(state["status"], "completed", state["error"])
        self.assertEqual(state["selection_mode"], "channel")
        self.assertEqual(state["targets"], [31, 255])
        self.assertEqual(state["completed_targets"], [31, 255])
        self.assertEqual((state["point_count"], state["reused_point_count"]), (8, 4))
        rows = self.rows(state["run_id"])
        self.assertEqual({(row["selection_mode"], int(row["target"])) for row in rows},
                         {("channel", target) for target in (0, 7, 31, 255)})
        self.assertEqual([int(row["target"]) for row in rows[:4]], [0, 0, 7, 7])
        self.assertTrue(all(float(row["capacitance"]) == -2e-12 for row in rows[:4]))
        self.assertTrue(all(row["screening_target"] == "" for row in rows))
        with self.manager.result_file(state["run_id"], "readings.csv").open(encoding="utf-8-sig", newline="") as stream:
            raw = list(csv.DictReader(stream))
        self.assertEqual(len(raw), 9)
        self.assertEqual(raw[0]["valid"], "False")
        self.assertEqual(raw[0]["raw_response"], "O/R,O/R")
        self.assertEqual({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.parent.iterdir()}, self.hashes)
        meta = json.loads(self.manager.result_file(state["run_id"], "meta.json").read_text())
        self.assertEqual(meta["data_target_count"], 4)
        self.assertEqual(meta["resume_provenance"]["planned_targets"], [0, 7, 31, 255])

    def test_nested_pixel_resume_keeps_inherited_targets_and_original_sparse_scope(self):
        self.save_pixel_parent(acquired=(0,), partial=7)
        real_emit = self.manager.emit
        def stop_after_first_new_pixel(event, payload):
            real_emit(event, payload)
            if event == "target_completed" and payload["target"] == 7:
                self.manager.stop_event.set()
        with patch.object(self.manager, "emit", side_effect=stop_after_first_new_pixel):
            self.manager.resume(self.parent_id)
            self.manager.thread.join(4)
        mid = self.manager.snapshot()
        self.assertEqual(mid["status"], "stopped", mid["error"])
        prepared = prepare_resume(self.root, mid["run_id"])
        self.assertEqual(prepared["config"]["targets"], [31, 255])
        self.assertEqual(prepared["provenance"]["planned_targets"], [0, 7, 31, 255])
        self.assertEqual(prepared["provenance"]["acquired_targets"], [0, 7])
        self.assertEqual(prepared["provenance"]["safely_finalized_targets"], [0, 7])
        self.manager.resume(mid["run_id"])
        self.manager.thread.join(4)
        completed = self.manager.snapshot()
        self.assertEqual(completed["status"], "completed", completed["error"])
        self.assertEqual(completed["targets"], [31, 255])
        self.assertEqual(completed["point_count"], 8)
        self.assertEqual({int(row["target"]) for row in self.rows(completed["run_id"])}, {0, 7, 31, 255})
        self.assertEqual({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.parent.iterdir()}, self.hashes)

    def test_resume_seeds_exact_original_values_and_finishes_only_missing_18_groups(self):
        with patch("lgad_web.hardware.run_measurement") as hardware:
            self.manager.resume(self.parent_id)
            self.manager.thread.join(4)
        hardware.assert_not_called()
        state = self.manager.snapshot()
        self.assertEqual(state["status"], "completed", state["error"])
        self.assertEqual(state["targets"], list(range(14, 32)))
        self.assertEqual(state["completed_targets"], list(range(14, 32)))
        self.assertEqual((state["point_count"], state["reused_point_count"]), (64, 28))
        rows = self.rows(state["run_id"])
        self.assertEqual(len({(r["selection_mode"], r["target"]) for r in rows}), 32)
        self.assertTrue(all(float(r["capacitance"]) == -2e-12 for r in rows[:28]))
        self.assertEqual({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.parent.iterdir()}, self.hashes)
        meta = json.loads(self.manager.result_file(state["run_id"], "meta.json").read_text())
        self.assertEqual((meta["reused_point_count"], meta["new_point_count"]), (28, 36))
        self.assertEqual(meta["config"]["sweep_profile"], "manual")
        self.assertEqual(meta["resume_provenance"]["acquired_not_finalized_targets"], [13])
        checkpoint = json.loads((self.root / state["run_id"] / "checkpoint.json").read_text())
        self.assertEqual(checkpoint["completed_targets"], list(range(14, 32)))

    def test_forged_start_cannot_skip_targets(self):
        payload = {**self.config, "resume_from": self.parent_id, "targets": [31]}
        with self.assertRaises(ValueError):
            self.manager.start(payload)
        self.assertFalse(self.manager.snapshot()["busy"])

    def test_nested_resume_skips_both_inherited_and_new_complete_groups(self):
        real_emit = self.manager.emit
        def stop_after_two(event, payload):
            real_emit(event, payload)
            if event == "target_completed" and payload.get("screening_target") == 15:
                self.manager.stop_event.set()
        with patch.object(self.manager, "emit", side_effect=stop_after_two):
            self.manager.resume(self.parent_id)
            self.manager.thread.join(4)
        state = self.manager.snapshot()
        self.assertEqual(state["status"], "stopped")
        prepared = prepare_resume(self.root, state["run_id"])
        self.assertEqual(prepared["config"]["targets"], list(range(16, 32)))
        self.assertEqual(prepared["provenance"]["acquired_targets"], list(range(16)))

    def test_resume_api_uses_saved_conditions_and_rejects_overrides(self):
        server = LocalServer(("127.0.0.1", 0), self.manager)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        def post(payload):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request("POST", "/api/resume", json.dumps(payload),
                               {"Content-Type": "application/json", "X-LGAD-Token": server.csrf_token})
            response = connection.getresponse(); status = response.status; data = response.read()
            connection.close()
            return status, json.loads(data)
        try:
            self.assertEqual(post({"run_id": self.parent_id, "frequency": 1000})[0], 400)
            status, state = post({"run_id": self.parent_id})
            self.assertEqual(status, 202, state)
            self.manager.thread.join(4)
            self.assertEqual(self.manager.snapshot()["status"], "completed")
        finally:
            server.shutdown(); worker.join(2); server.server_close()
