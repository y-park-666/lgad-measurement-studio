"""Scientific and file-boundary regression tests for offline analysis."""
import csv
import io
import json
import tempfile
import unittest
from pathlib import Path

from lgad_web.analysis import AnalysisService, summary_csv


IV_HEADER = "# Vinput(V)\tVsmu(V)\tIsmu(A)\tIpau(A)\n"


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.runs = self.root / "data/runs"
        self.runs.mkdir(parents=True)
        self.legacy = self.root / "legacy"
        self.legacy.mkdir()
        self.service = AnalysisService(self.runs, self.legacy)

    def tearDown(self):
        self.temporary.cleanup()

    def legacy_file(self, name, content, folder="IV_PIXEL_2026-11-12T174955"):
        directory = self.legacy / "2026-11-12/Sensor" / folder
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text(content, encoding="utf-8")
        return path

    def analyze_first(self, **settings):
        session = self.service.list_sessions()["sessions"][0]
        return self.service.analyze({"session_id": session["id"], **settings})

    def test_tab_header_space_data_and_measured_interpolation(self):
        path = self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n-100 -90 -1e-6 2e-6\n-200 -180 -3e-6 4e-6\n")
        original = path.read_bytes()
        result = self.analyze_first(reference_voltage=135)
        trace = result["traces"][0]
        self.assertEqual(trace["label"], "A00")
        self.assertEqual((trace["row"], trace["column"]), (0, 0))
        self.assertEqual(trace["points"][2]["voltage"], 180)
        self.assertAlmostEqual(trace["metrics"]["current_at_reference"], 2e-6)
        self.assertEqual(result["summary"]["coverage"], 1 / 256)
        self.assertEqual(path.read_bytes(), original)
        command = self.analyze_first(reference_voltage=135, voltage_axis="command", current_channel="pau")
        self.assertAlmostEqual(command["traces"][0]["metrics"]["current_at_reference"], 2.7e-6)
        self.assertIsNone(self.analyze_first(reference_voltage=250)["traces"][0]["metrics"]["current_at_reference"])

    def test_foldback_preserves_acquisition_order(self):
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n-100 -100 -1e-6 0\n-200 -150 -2e-6 0\n-250 -140 -9e-6 0\n")
        trace = self.analyze_first(reference_voltage=145)["traces"][0]
        self.assertEqual([p["voltage"] for p in trace["points"]], [0, 100, 150, 140])
        self.assertTrue(all(p["branch"] == "outward" for p in trace["points"]))
        self.assertAlmostEqual(trace["metrics"]["current_at_reference"], 1.9e-6)

    def test_later_exact_foldback_value_does_not_override_first_bracket(self):
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n-100 -100 -1e-6 0\n-200 -150 -2e-6 0\n-250 -145 -9e-6 0\n")
        trace = self.analyze_first(reference_voltage=145)["traces"][0]
        self.assertAlmostEqual(trace["metrics"]["current_at_reference"], 1.9e-6)

    def test_multileg_metrics_use_only_first_leg_and_plot_gaps(self):
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n-100 -100 -1e-6 0\n-200 -200 -2e-6 0\n-100 -100 -3e-6 0\n0 0 -4e-6 0\n-100 -100 -9e-6 0\n-200 -200 -8e-6 0\n")
        result = self.analyze_first(reference_voltage=100)
        trace = result["traces"][0]
        self.assertEqual(trace["metrics"]["current_at_reference"], 1e-6)
        self.assertEqual([p["sweep_leg"] for p in trace["points"] if p["voltage"] is not None], [0, 0, 0, 2, 2])
        self.assertTrue(any(p["voltage"] is None for p in trace["points"]))
        self.assertTrue(any("More than two" in w for w in trace["warnings"]))

    def test_return_sweep_does_not_contaminate_outward_metrics(self):
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n-100 -100 -1e-6 0\n-200 -200 -2e-6 0\n-100 -100 -9e-6 0\n0 0 -8e-6 0\n")
        outward = self.analyze_first(reference_voltage=50)
        returned = self.analyze_first(reference_voltage=50, sweep_branch="return")
        all_legs = self.analyze_first(reference_voltage=50, sweep_branch="all")
        self.assertEqual(len(outward["traces"][0]["points"]), 3)
        self.assertAlmostEqual(outward["traces"][0]["metrics"]["current_at_reference"], .5e-6)
        self.assertAlmostEqual(returned["traces"][0]["metrics"]["current_at_reference"], 8.5e-6)
        self.assertEqual(all_legs["traces"][0]["metrics"]["current_at_reference"], outward["traces"][0]["metrics"]["current_at_reference"])

    def test_three_sustained_threshold_and_left_censoring(self):
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n-10 -10 -2e-6 0\n-20 -20 0 0\n-30 -30 -2e-6 0\n-40 -40 -3e-6 0\n-50 -50 -4e-6 0\n")
        self.legacy_file("IV_PIXEL_Sensor_A01.txt", IV_HEADER + "-10 -10 -2e-6 0\n-20 -20 -3e-6 0\n-30 -30 -4e-6 0\n")
        traces = self.analyze_first()["traces"]
        self.assertEqual(traces[0]["metrics"]["threshold_status"], "crossed")
        self.assertAlmostEqual(traces[0]["metrics"]["threshold_voltage"], 25)
        self.assertEqual(traces[1]["metrics"]["threshold_status"], "left_censored")
        self.assertIsNone(traces[1]["metrics"]["threshold_voltage"])

    def test_nan_and_malformed_lines_are_visible_and_not_zero_filled(self):
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n-100 -100 NaN inf\nbroken line\n-200 -200 -2e-6 1e-6\n")
        result = self.analyze_first(reference_voltage=150)
        trace = result["traces"][0]
        self.assertIsNone(trace["points"][1]["current_smu"])
        self.assertIsNone(trace["points"][2]["voltage"])
        self.assertIsNone(trace["metrics"]["current_at_reference"])
        self.assertEqual(result["summary"]["skipped_rows"], 1)
        self.assertEqual(result["summary"]["missing_values"], 2)
        self.assertTrue(result["warnings"])
        json.dumps(result, allow_nan=False)

    def test_row_and_column_maps_do_not_forge_pixels(self):
        self.legacy_file("IV_ROW_Sensor_A.txt", IV_HEADER + "0 0 0 0\n-200 -200 -16e-6 0\n", "IV_ROW_2026-11-12T174955")
        row = self.analyze_first()
        self.assertEqual(row["map"]["mode"], "row")
        self.assertEqual(row["map"]["values"][0]["value"], 16e-6)
        self.assertIsNone(row["map"]["values"][0]["column"])
        self.assertEqual(row["summary"]["coverage"], 1 / 16)
        self.legacy_file("IV_COLUMN_Sensor_04.txt", IV_HEADER + "0 0 0 0\n-200 -200 -7e-6 0\n", "IV_COL_2026-11-12T180000")
        column = self.analyze_first()
        self.assertEqual(column["map"]["mode"], "column")
        self.assertEqual(column["traces"][0]["column"], 4)
        self.assertIsNone(column["traces"][0]["row"])

    def test_mixed_folder_is_not_256_pixel_coverage(self):
        self.legacy_file("IV_ROW_Sensor_A.txt", IV_HEADER + "0 0 0 0\n", "IV_MIXED_2026-11-12T174955")
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n", "IV_MIXED_2026-11-12T174955")
        result = self.analyze_first()
        self.assertEqual(result["map"]["mode"], "mixed")
        self.assertIsNone(result["summary"]["coverage"])

    def test_browser_simulation_has_no_fabricated_readback_or_disabled_current(self):
        directory = self.runs / "test-run"
        directory.mkdir()
        (directory / "meta.json").write_text(json.dumps({"sensor_name": "Sim", "kind": "IV", "simulation": True, "selection_mode": "channel", "created_at": "2026-11-13T00:00:00", "status": "completed"}))
        (directory / "points.csv").write_text("time,kind,simulation,selection_mode,target,voltage,current_smu,current_pau,capacitance,resistance\nnow,IV,True,channel,0,0,1e-9,,,\nnow,IV,True,channel,0,-200,2e-6,,,\n")
        result = self.analyze_first()
        trace = result["traces"][0]
        self.assertTrue(trace["simulation"])
        self.assertEqual(trace["voltage_source"], "command")
        self.assertIsNone(trace["points"][0]["voltage_measured"])
        self.assertIsNone(trace["points"][0]["current_pau"])
        self.assertFalse(result["summary"]["readback_available"])
        self.assertTrue(any("readback is absent" in w for w in trace["warnings"]))
        pau = self.analyze_first(current_channel="pau")
        self.assertIsNone(pau["summary"]["current_at_reference_median"])

    def test_cv_has_explicit_bias_axis_and_inverse_capacitance(self):
        self.legacy_file("CV_PIXEL_Sensor_B02.txt", "# Vpau(V) C(F) R(Ohm) Ipau(A)\n0 4e-12 100 1e-9\n-200 2e-12 300 2e-9\n", "CV_PIXEL_2026-11-12T174955")
        result = self.analyze_first(reference_voltage=100)
        trace = result["traces"][0]
        self.assertEqual(trace["kind"], "CV")
        self.assertEqual(trace["points"][1]["inverse_c2"], .25)
        self.assertAlmostEqual(trace["metrics"]["capacitance_at_reference"], 3e-12)
        self.assertFalse(trace["readback_available"])
        self.assertAlmostEqual(result["map"]["values"][0]["value"], 3e-12)

    def test_plateau_and_tracking_loss_are_only_suspected_limiting(self):
        content = IV_HEADER + "0 0 0 0\n-100 -100 -1e-6 0\n-200 -180 -.001 0\n-220 -181 -.001 0\n-240 -182 -.001 0\n"
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", content)
        trace = self.analyze_first()["traces"][0]
        self.assertTrue(trace["metrics"]["limiting_suspected"])
        self.assertIsNone(trace["metrics"]["k_voltage"])
        self.assertTrue(any("no compliance status" in w for w in trace["warnings"]))

    def test_k_candidate_uses_adjacent_slopes_not_current_threshold(self):
        rows = [(0, 1e-9), (20, 1e-9), (40, 1e-9), (60, 1e-9), (80, 1e-9), (100, 1e-9), (120, 1e-7), (140, 1.1e-7)]
        text = IV_HEADER + "".join(f"{-v} {-v} {-current} 0\n" for v, current in rows)
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", text)
        result = self.analyze_first()
        trace = result["traces"][0]
        self.assertEqual(trace["metrics"]["k_voltage"], 100)
        self.assertEqual(trace["metrics"]["threshold_status"], "not_reached")
        self.assertAlmostEqual(trace["points"][5]["k_factor"], 495)
        self.assertIsNone(self.analyze_first(k_min_voltage=110)["traces"][0]["metrics"]["k_voltage"])

    def test_k_neighborhood_rejects_physical_voltage_foldback(self):
        voltages = [0, 20, 40, 60, 80, 100, 120, 140]
        measured = [0, 20, 40, 60, 80, 100, 99, 98]
        currents = [1e-9, 1e-9, 1e-9, 1e-9, 1e-9, 1e-9, 1e-12, 1e-12]
        text = IV_HEADER + "".join(f"{-v} {-m} {-i} 0\n" for v, m, i in zip(voltages, measured, currents))
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", text)
        trace = self.analyze_first()["traces"][0]
        self.assertIsNone(trace["metrics"]["k_voltage"])
        self.assertIsNone(trace["points"][5]["k_factor"])
        self.assertTrue(any("foldback" in w for w in trace["warnings"]))

    def test_import_generic_units_and_unknown_provenance(self):
        imported = self.service.import_files({"files": [{"name": "IV_PIXEL_Test_C03.csv", "content": "V(V),I(uA)\n0,1\n100,3\n200,5\n"}]})
        result = self.service.analyze({"session_id": imported["session_id"], "reference_voltage": 100})
        self.assertAlmostEqual(result["traces"][0]["metrics"]["current_at_reference"], 3e-6)
        self.assertEqual(result["traces"][0]["voltage_polarity"], 1)
        self.assertIsNone(result["session"]["simulation"])
        self.assertEqual(result["traces"][0]["target"], 35)
        self.assertTrue((self.root / "data/analysis_imports").is_dir())

    def test_import_browser_preserves_explicit_simulation(self):
        content = "kind,simulation,selection_mode,target,voltage,current_smu\nIV,True,row,3,0,1e-9\nIV,True,row,3,-200,1e-6\n"
        imported = self.service.import_files({"files": [{"name": "points.csv", "content": content}]})
        self.assertTrue(imported["session"]["simulation"])
        self.assertEqual(imported["session"]["selection_mode"], "row")

    def test_unsupported_torino_pad_currents_are_not_merged(self):
        imported = self.service.import_files({"files": [{"name": "wafer.csv", "content": "sourceV,IBACK,PAD1,PAD2,PAD3,IGR\n0,1,2,3,4,5\n"}]})
        result = self.service.analyze({"session_id": imported["session_id"]})
        self.assertEqual(result["traces"], [])
        self.assertTrue(any("multi-pad" in w for w in result["warnings"]))

    def test_paths_symlinks_and_generated_folders_are_excluded(self):
        real = self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n")
        outside = self.root / "secret.txt"
        outside.write_text(IV_HEADER + "0 0 1 0\n")
        (real.parent / "IV_PIXEL_Sensor_A01.txt").symlink_to(outside)
        excluded = self.legacy / "analysis_output/IV_PIXEL_2026-11-12T180000"
        excluded.mkdir(parents=True)
        (excluded / "IV_PIXEL_Sensor_A02.txt").write_text(IV_HEADER + "0 0 9 0\n")
        self.assertEqual(len(self.service.list_sessions()["sessions"]), 1)
        self.assertEqual(len(self.analyze_first()["traces"]), 1)
        for session_id in ("../../secret.txt", str(real.parent), "0" * 24):
            with self.subTest(session_id=session_id), self.assertRaises(ValueError):
                self.service.analyze({"session_id": session_id})
        for name in ("../file.csv", "/tmp/file.csv", "folder\\file.csv", "file\x00.csv", ".file.csv", "analysis_report.csv", "file.py"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.service.import_files({"files": [{"name": name, "content": "v,i\n0,1"}]})

    def test_upload_limits_duplicates_and_settings_validation(self):
        for payload in ({"files": []}, {"files": [{"name": "x.txt", "content": "x" * (2 * 1024 * 1024 + 1)}]}, {"files": [{"name": "a.csv", "content": "v,i"}, {"name": "A.csv", "content": "v,i"}]}):
            with self.subTest(payload_keys=list(payload)), self.assertRaises(ValueError):
                self.service.import_files(payload)
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n")
        for settings in ({"reference_voltage": "NaN"}, {"threshold_current": 0}, {"current_channel": "guard"}, {"selected_targets": "A00"}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.analyze_first(**settings)

    def test_comparison_and_csv_include_all_traces_and_formula_safety(self):
        self.legacy_file("IV_PIXEL_Sensor_A00.txt", IV_HEADER + "0 0 0 0\n-200 -200 -1e-6 0\n")
        imported = self.service.import_files({"sensor_name": "=SENSOR", "files": [{"name": "test.csv", "content": "v,i\n0,1e-9\n200,2e-6\n"}]})
        primary = next(s for s in self.service.list_sessions()["sessions"] if s["source"] == "legacy")
        result = self.service.analyze({"session_id": primary["id"], "compare_session_id": imported["session_id"], "selected_targets": []})
        self.assertEqual(len(result["comparison"]["traces"]), 1)
        rows = list(csv.DictReader(io.StringIO(summary_csv(result))))
        self.assertEqual([r["dataset"] for r in rows], ["primary", "comparison"])
        self.assertEqual(rows[1]["sensor_name"], "'=SENSOR")
        self.assertEqual(rows[0]["current_channel"], "smu")
        self.assertEqual(rows[0]["sweep_branch"], "outward")
        self.assertTrue(rows[0]["reference_commit"])
        self.assertEqual(self.service.summary_csv(result), summary_csv(result))


if __name__ == "__main__":
    unittest.main()
