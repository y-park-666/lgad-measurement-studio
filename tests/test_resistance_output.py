import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lgad_web.resistance_output import ResistanceOutput


class ResistanceOutputTests(unittest.TestCase):
    def rows(self, result):
        with Path(result["result_csv_path"]).open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_ac_progress_and_final_result_use_same_files(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = ResistanceOutput({"result_path": str(root / "chosen")}, root / "default")
            directory = output.prepare()
            first = {"index": 1, "resistance_ohm": 2256.1, "status": "ok", "raw": "+2.2561e+03,"}
            overrange = {"index": 1, "resistance_ohm": None, "status": "overrange", "raw": "O/R,"}
            start = {
                "kind": "ac_bias", "mode": "hardware", "status": "running",
                "sample_name": "  =SUM(1,2)", "ac_drive_v": 0.01, "frequency_hz": 1000,
                "groups": [{"bias_requested_v": 0.0, "bias_setpoint_v": 0.0, "readings": [first]}],
            }
            progress = output.save(start)
            self.assertEqual(directory.parent, root / "chosen")
            self.assertEqual([row["bias_requested_v"] for row in self.rows(progress)], ["0.0"])
            self.assertEqual(self.rows(progress)[0]["run_status"], "running")

            second = {"bias_requested_v": 0.5, "bias_setpoint_v": 0.5, "readings": [overrange]}
            final = output.save(dict(start, status="completed", groups=[*start["groups"], second]))
            self.assertEqual(final["result_csv_path"], progress["result_csv_path"])
            self.assertEqual(final["result_json_path"], progress["result_json_path"])
            self.assertEqual(json.loads(Path(final["result_json_path"]).read_text()), final)
            rows = self.rows(final)
            self.assertEqual([row["bias_setpoint_v"] for row in rows], ["0.0", "0.5"])
            self.assertEqual([row["status"] for row in rows], ["ok", "overrange"])
            self.assertEqual(rows[0]["sample_name"], "'  =SUM(1,2)")
            self.assertEqual(rows[0]["instrument_response"], "+2.2561e+03,")
            self.assertEqual(rows[1]["resistance_ohm"], "")
            self.assertEqual({path.name for path in directory.iterdir()}, {"readings.csv", "resistance.json"})

    def test_dc_uses_default_when_no_directory_is_entered(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = ResistanceOutput({"result_path": ""}, root)
            result = output.save({"mode": "simulation", "drive_level_v": 1,
                                  "readings": [{"index": 1, "resistance_ohm": 42, "status": "ok", "raw": "42,"}]})
            self.assertEqual(Path(result["result_path"]).parent, root)
            rows = self.rows(result)
            self.assertEqual(rows[0]["kind"], "dc")
            self.assertEqual(rows[0]["bias_requested_v"], "")
            self.assertEqual(rows[0]["resistance_ohm"], "42")

    def test_invalid_directory_fails_before_saving(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(ValueError, "absolute"):
                ResistanceOutput({"result_path": "relative/path"}, root)
            file_path = root / "existing-file"
            file_path.touch()
            output = ResistanceOutput({"result_path": str(file_path)}, root)
            with self.assertRaisesRegex(ValueError, "Could not write"):
                output.prepare()
            self.assertIsNone(output.directory)
