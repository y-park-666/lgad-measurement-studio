"""Saved-curve Vgl screening; never opens acquisition or instrument adapters."""
import copy
import csv
import json
import math
from pathlib import Path
import tempfile
import unittest

from lgad_web.analysis import AnalysisService
from lgad_web.screening import summarize_screening


def configuration(**changes):
    result = {"kind": "CV", "mode": "hardware", "selection_mode": "screening",
              "start_voltage": 0., "end_voltage": -60., "voltage_step": .2,
              "cv_calibration_status": "unverified"}
    result.update(changes)
    return result


def curve(mode="row", target=0, knee=49., step=.2, transition=2.):
    result = []
    for index in range(round(60 / step) + 1):
        bias = round(index * step, 8)
        inverse = (1e-6 + 1e-8 * min(bias, knee) + 8e-5 * min(max(bias-knee, 0), transition)
                   + 1e-8 * max(bias-knee-transition, 0))
        result.append({"selection_mode": mode, "target": target, "kind": "CV",
                       "voltage": -bias, "capacitance": 1e-12 / math.sqrt(inverse),
                       "resistance": 1e8, "simulation": False})
    return result


class ScreeningVglTests(unittest.TestCase):
    def test_same_group_fit_and_statistics_contract_as_result_analysis(self):
        points = curve() + curve("column", 2, knee=49.2)
        original = copy.deepcopy(points)
        config = configuration()
        result = summarize_screening(points, config, "saved-groups", voltage=-50)
        cv = result["cv_analysis"]
        self.assertEqual(cv["sweep_branch"], "first_outward")
        self.assertEqual(cv["voltage_source"], "command")
        self.assertEqual(cv["calibration_status"], "unverified")
        self.assertEqual(cv["observed_group_count"], 2)
        self.assertEqual(cv["distributions"]["row"]["count"], 1)
        self.assertIsNone(cv["distributions"]["row"]["std"])
        self.assertAlmostEqual(cv["rows"][0]["vgl"], 49, places=5)
        self.assertAlmostEqual(cv["columns"][0]["vgl"], 49.2, places=5)
        self.assertEqual(cv["rows"][0]["point_count"], 301)
        self.assertEqual(result["rows"][0]["point_count"], 301)
        self.assertEqual(result["columns"][2]["point_count"], 301)
        self.assertEqual(len(cv["projection"]["values"]), 1)
        self.assertFalse(cv["projection"]["measured"])
        self.assertEqual(points, original)
        json.dumps(result, allow_nan=False)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "saved-groups"
            run.mkdir()
            metadata = {"id": run.name, "kind": "CV", "sensor_name": "CV_SCREENING_TEST",
                        "selection_mode": "screening", "status": "completed", "mode": "hardware",
                        "simulation": False, "created_at": "2026-12-02T12:00:00+09:00", "config": config}
            (run / "meta.json").write_text(json.dumps(metadata))
            with (run / "points.csv").open("w", newline="") as stream:
                writer = csv.DictWriter(stream, list(points[0]))
                writer.writeheader()
                writer.writerows(points)
            service = AnalysisService(root, legacy_root=root / "no-legacy")
            session = next(s for s in service.list_sessions()["sessions"] if s["source"] == "browser")
            analysis = service.analyze({"session_id": session["id"], "analysis_kind": "CV"})
            for scope in ("rows", "columns"):
                for expected, actual in zip(analysis["cv_analysis"][scope], cv[scope]):
                    for key in ("vgl", "vfd", "status", "flags", "fit_window_sensitivity"):
                        self.assertEqual(expected[key], actual[key], (scope, key))

    def test_first_outward_curve_never_mixes_return_or_repeated_sweeps(self):
        outward = curve()
        returned = list(reversed(curve(knee=45)[:-1]))
        points = outward + returned + curve(knee=52)[1:]
        cv = summarize_screening(points, configuration(), "multi-leg")["cv_analysis"]
        row = cv["rows"][0]
        self.assertAlmostEqual(row["vgl"], 49, places=5)
        self.assertEqual(row["point_count"], len(outward))
        self.assertEqual(row["acquired_point_count"], len(points))

    def test_return_cannot_rescue_an_incomplete_first_outward_curve(self):
        first = [p for p in curve() if abs(p["voltage"]) <= 45]
        returned = list(reversed([p for p in curve(knee=30) if abs(p["voltage"]) < 45]))
        cv = summarize_screening(first + returned, configuration())["cv_analysis"]
        self.assertIsNone(cv["rows"][0]["vgl"])
        self.assertEqual(cv["rows"][0]["status"], "unavailable")

    def test_nonpositive_capacitance_or_rp_and_missing_samples_break_fit_continuity(self):
        for field, value in (("capacitance", 0.), ("capacitance", None), ("resistance", -1.)):
            with self.subTest(field=field, value=value):
                points = curve()
                next(p for p in points if p["voltage"] == -50.)[field] = value
                result = summarize_screening(points, configuration())["cv_analysis"]
                entry = result["rows"][0]
                self.assertIsNone(entry["vgl"])
                self.assertEqual(entry["status"], "unavailable")
                self.assertTrue(any("Excluded" in flag for flag in entry["flags"]))

    def test_partial_row_or_column_results_do_not_invent_missing_group_fits(self):
        for mode in ("row", "column"):
            with self.subTest(mode=mode):
                points = curve(mode, 3) + curve(mode, 5)[:25]
                result = summarize_screening(points, configuration(selection_mode=mode))["cv_analysis"]
                key, absent = ("rows", "columns") if mode == "row" else ("columns", "rows")
                self.assertEqual([entry["target"] for entry in result[key]], [3, 5])
                self.assertEqual(result[absent], [])
                self.assertEqual(result["distributions"][mode]["count"], 1)
                self.assertEqual(result["distributions"][mode]["unavailable_count"], 1)
                self.assertEqual(result["projection"]["values"], [])

    def test_coarse_transition_remains_explicitly_provisional(self):
        result = summarize_screening(curve(step=.5, transition=.6), configuration())["cv_analysis"]
        self.assertIsNotNone(result["rows"][0]["vgl"])
        self.assertEqual(result["rows"][0]["status"], "provisional")
        self.assertTrue(any("Sparse transition" in flag for flag in result["rows"][0]["flags"]))

    def test_empty_cv_and_iv_contracts_remain_unmeasured(self):
        cv = summarize_screening([], configuration())["cv_analysis"]
        self.assertEqual(cv["rows"], [])
        self.assertEqual(cv["columns"], [])
        self.assertEqual(cv["observed_group_count"], 0)
        iv = summarize_screening([], configuration(kind="IV", screening_current_channel="pau"))
        self.assertNotIn("cv_analysis", iv)
        with self.assertRaises(ValueError):
            summarize_screening([], configuration(kind="IV", selection_mode="row", screening_current_channel="pau"))

    def test_mixed_hardware_simulation_origins_do_not_form_projection(self):
        points = curve() + curve("column")
        for point in points:
            point["simulation"] = point["selection_mode"] == "column"
        result = summarize_screening(points, configuration())["cv_analysis"]
        self.assertEqual(result["projection"]["values"], [])
        self.assertFalse(result["rows"][0]["simulation"])
        self.assertTrue(result["columns"][0]["simulation"])


if __name__ == "__main__":
    unittest.main()
