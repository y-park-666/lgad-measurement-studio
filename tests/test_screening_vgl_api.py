"""The measurement card reads saved depletion curves without acquiring data."""
import csv
import hashlib
import http.client
import json
import math
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from lgad_web.engine import RunManager
from lgad_web.server import LocalServer


class ScreeningVglApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.manager = RunManager(Path(self.temporary.name) / "runs")
        self.server = LocalServer(("127.0.0.1", 0), self.manager)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.run_id = "20261202-000000-abcdef12"
        self.directory = self.manager.data_dir / self.run_id
        self.directory.mkdir()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(2)
        self.server.server_close()
        self.manager.shutdown()
        self.temporary.cleanup()

    def save_curves(self, selection="screening"):
        config = {"kind": "CV", "selection_mode": selection, "mode": "hardware",
                  "end_voltage": -60, "cv_calibration_status": "unverified",
                  "measurement_system": "matrix", "sensor_name": "OFFLINE-CARD"}
        (self.directory / "meta.json").write_text(json.dumps({"id": self.run_id, "config": config}))
        with (self.directory / "points.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, ["kind", "selection_mode", "target", "voltage", "capacitance", "resistance", "simulation"])
            writer.writeheader()
            for mode, knee in (("row", 49.), ("column", 49.2)):
                if selection != "screening" and selection != mode:
                    continue
                for index in range(301):
                    voltage = index * .2
                    y = (1e-6 + 1e-8 * min(voltage, knee)
                         + 8e-5 * min(max(voltage - knee, 0), 2)
                         + 1e-8 * max(voltage - knee - 2, 0))
                    writer.writerow({"kind": "CV", "selection_mode": mode, "target": 0,
                                     "voltage": -voltage, "capacitance": 1e-12 / math.sqrt(y),
                                     "resistance": 1e8, "simulation": False})

    def get(self, bias):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        connection.request("GET", f"/api/screening/{self.run_id}?voltage={bias}")
        response = connection.getresponse()
        status, result = response.status, json.loads(response.read())
        connection.close()
        return status, result

    def hashes(self):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.directory.iterdir() if p.is_file()}

    def test_vgl_uses_the_whole_curve_and_is_independent_of_comparison_bias(self):
        self.save_curves()
        before = self.hashes()
        with patch.object(self.manager, "start", side_effect=AssertionError("Acquisition called")), patch.object(self.manager, "auxiliary", side_effect=AssertionError("Instrument command called")):
            status, at_40 = self.get(-40)
            self.assertEqual(status, 200, at_40)
            status, at_60 = self.get(-60)
            self.assertEqual(status, 200, at_60)
        fit = at_40["cv_analysis"]
        self.assertAlmostEqual(fit["rows"][0]["vgl"], 49, places=3)
        self.assertAlmostEqual(fit["columns"][0]["vgl"], 49.2, places=3)
        self.assertEqual(fit, at_60["cv_analysis"])
        self.assertNotEqual(at_40["rows"][0]["value"], at_60["rows"][0]["value"])
        self.assertFalse(fit["projection"]["measured"])
        self.assertEqual(len(fit["projection"]["values"]), 1)
        self.assertEqual(self.hashes(), before)
        self.assertFalse(self.manager.snapshot()["busy"])

    def test_row_only_or_column_only_curves_have_a_distribution_without_a_projection(self):
        for mode, present, absent in (("row", "rows", "columns"), ("column", "columns", "rows")):
            with self.subTest(mode=mode):
                self.save_curves(mode)
                status, result = self.get(-60)
                self.assertEqual(status, 200, result)
                analysis = result["cv_analysis"]
                self.assertEqual(len(analysis[present]), 1)
                self.assertEqual(analysis[absent], [])
                self.assertEqual(analysis["projection"]["values"], [])
                self.assertAlmostEqual(analysis[present][0]["vgl"], 49 if mode == "row" else 49.2, places=3)


if __name__ == "__main__":
    unittest.main()
