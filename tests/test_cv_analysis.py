"""Independent numerical fixtures for depletion fits and aggregate projections."""
import copy
import csv
import io
import json
import math
import tempfile
import unittest
from pathlib import Path

from lgad_web.analysis import AnalysisService, summary_csv
from lgad_web.cv_analysis import fit_depletion, summarize_cv, validate_windows


def fixture(step=.2):
    """Known intersections at40 and45V, generated independently of the fitter."""
    result = []
    for i in range(round(60 / step) + 1):
        x = round(i * step, 8)
        if x <= 40:
            inverse = .0002 + .000001 * x
        elif x <= 45:
            inverse = .00024 + .002 * (x - 40)
        else:
            inverse = .01024 + .00001 * (x - 45)
        result.append({"voltage": x, "capacitance": 1e-12 / math.sqrt(inverse), "resistance": 1e9})
    return result


class DepletionFitTests(unittest.TestCase):
    def test_known_three_line_intersections_and_no_input_mutation(self):
        points = fixture()
        original = copy.deepcopy(points)
        fit = fit_depletion(points)
        self.assertEqual(fit["status"], "valid", fit)
        self.assertAlmostEqual(fit["vgl"], 40, places=8)
        self.assertAlmostEqual(fit["vfd"], 45, places=8)
        self.assertAlmostEqual(fit["vbulk"], 5, places=8)
        self.assertEqual(points, original)
        self.assertIsNotNone(fit["fit_window_sensitivity"])
        self.assertEqual(len(fit["windows"]), 3)
        self.assertAlmostEqual(fit["windows"][1]["slope"], .002, places=10)

    def test_manual_windows_are_reproducible_in_display_units(self):
        fit = fit_depletion(fixture(), [[15, 35], [40.2, 44.8], [50, 60]])
        self.assertEqual(fit["fit_mode"], "manual")
        self.assertAlmostEqual(fit["vgl"], 40, places=8)
        self.assertAlmostEqual(fit["vfd"], 45, places=8)
        for window in fit["windows"]:
            for point in window["points"]:
                self.assertAlmostEqual(window["slope"] * point["voltage"] + window["intercept"], point["inverse_c2"], places=10)

    def test_return_leg_reversal_preserves_adjacency_and_intersections(self):
        fit = fit_depletion(list(reversed(fixture())))
        self.assertAlmostEqual(fit["vgl"], 40, places=8)
        self.assertAlmostEqual(fit["vfd"], 45, places=8)

    def test_nearly_flat_tail_noise_does_not_use_r2_as_an_amplitude_test(self):
        points = fixture()
        for point in points:
            if point["voltage"] > 45:
                inverse = .01024 + .000002 * math.sin(point["voltage"] * 3)
                point["capacitance"] = 1e-12 / math.sqrt(inverse)
        fit = fit_depletion(points)
        self.assertEqual(fit["status"], "valid", fit)
        self.assertLess(fit["windows"][2]["r2"], .95)
        self.assertLess(fit["windows"][2]["normalized_rmse"], .01)
        self.assertAlmostEqual(fit["vgl"], 40, places=8)

    def test_constant_and_single_slope_curves_do_not_invent_knees(self):
        for points in ([{"voltage": x, "capacitance": 1e-11, "resistance": 1e9} for x in range(61)],
                       [{"voltage": x, "capacitance": 1e-12 / math.sqrt(.001 + .0001*x), "resistance": 1e9} for x in range(61)]):
            fit = fit_depletion(points)
            self.assertIsNone(fit["vgl"])
            self.assertEqual(fit["status"], "unavailable")

    def test_gap_through_knee_is_not_bridged(self):
        points = fixture()
        for point in points:
            if 39 <= point["voltage"] <= 46:
                point["capacitance"] = None
        fit = fit_depletion(points)
        self.assertIsNone(fit["vgl"])
        self.assertGreater(fit["excluded_count"], 0)
        self.assertTrue(any("gaps" in flag for flag in fit["flags"]))

    def test_nonpositive_c_and_r_are_never_abs_transformed_into_valid_data(self):
        points = fixture()
        points[10]["capacitance"] = -1e-12
        points[11]["resistance"] = -100
        fit = fit_depletion(points)
        self.assertEqual(fit["excluded_count"], 2)
        self.assertEqual(fit["status"], "provisional")
        self.assertTrue(any("nonpositive Rp" in flag for flag in fit["flags"]))
        self.assertAlmostEqual(fit["vgl"], 40, places=8)

    def test_manual_window_with_missing_interior_is_not_stitched(self):
        points = fixture()
        points[211]["capacitance"] = None
        fit = fit_depletion(points, [[15,35],[40.2,44.8],[50,60]])
        self.assertEqual(fit["status"], "unavailable")
        self.assertIsNone(fit["vgl"])

    def test_sparse_middle_is_explicitly_provisional(self):
        points = fixture(1)
        fit = fit_depletion(points, [[15,35],[41,43],[50,60]])
        self.assertAlmostEqual(fit["vgl"], 40, places=8)
        self.assertEqual(fit["status"], "provisional")
        self.assertTrue(any("Sparse transition" in flag for flag in fit["flags"]))

    def test_window_validation(self):
        self.assertIsNone(validate_windows(None))
        self.assertEqual(validate_windows([[1,2],[3,4],[5,6]]), [[1.,2.],[3.,4.],[5.,6.]])
        for value in ("auto", [[1,2]], [[1,2],[2,3],[4,5]], [[1,2],[3,float('nan')],[5,6]], [[False,2],[3,4],[5,6]]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_windows(value)

    def test_group_projection_is_estimated_and_does_not_count_as_pad_qc(self):
        traces = []
        for mode, values in (("row", [40,42]), ("column",[39,43])):
            for target, value in enumerate(values):
                traces.append({"id":f"{mode}{target}","kind":"CV","label":f"{mode}{target}","target":target,
                               "row":target if mode=='row' else None,"column":target if mode=='column' else None,
                               "selection_mode":mode,"cv_fit":{"vgl":value,"vfd":value+5,"status":"provisional","flags":["example"]}})
        result = summarize_cv(traces)
        self.assertEqual(result["qc_individual_pad_count"], 0)
        self.assertEqual(result["quantity_scope"], "aggregate_group_candidates")
        projection = result["projection"]
        self.assertFalse(projection["measured"])
        self.assertEqual([p["value"] for p in projection["values"]], [38,42,40,44])
        self.assertTrue(all(not p["measured"] for p in projection["values"]))
        self.assertEqual(result["distributions"]["row"]["provisional_count"], 2)
        self.assertIn("not 256 measured", projection["warning"])
        # Duplicate row0 must remain ambiguous, rather than silently averaged.
        result = summarize_cv(traces + [copy.deepcopy(traces[0])])
        self.assertEqual({p["row"] for p in result["projection"]["values"]}, {1})

    def test_simulation_and_hardware_are_never_combined_into_projection(self):
        traces = [{"id":mode,"kind":"CV","label":mode,"target":0,"row":0 if mode=='row' else None,
                   "column":0 if mode=='column' else None,"selection_mode":mode,"simulation":sim,
                   "cv_fit":{"vgl":40,"vfd":45,"status":"valid","flags":[]}}
                  for mode,sim in (("row",False),("column",True))]
        result = summarize_cv(traces)
        self.assertEqual(result["projection"]["values"], [])
        self.assertIn("origins are mixed", result["projection"]["warning"])
        self.assertFalse(result["rows"][0]["simulation"])
        self.assertTrue(result["columns"][0]["simulation"])
        traces[1]["simulation"] = None
        self.assertEqual(summarize_cv(traces)["projection"]["values"], [])

    def test_individual_pad_acquisition_and_fit_counts_are_distinct(self):
        traces = [{"id":str(i),"kind":"CV","label":str(i),"target":i,"row":0,"column":i,
                   "selection_mode":"channel","simulation":sim,
                   "cv_fit":{"vgl":value,"status":status,"flags":[]}}
                  for i,(value,status,sim) in enumerate(((40,"valid",False),(None,"unavailable",False),(41,"provisional",False),(42,"valid",True)))]
        result = summarize_cv(traces)
        self.assertEqual(result["individual_pad_acquired_target_count"], 4)
        self.assertEqual(result["individual_pad_fit_count"], 3)
        self.assertEqual(result["qc_individual_pad_count"], 1)


class CvAnalysisServiceTests(unittest.TestCase):
    def test_blank_unused_cv_channels_are_not_reported_as_malformed_readings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AnalysisService(root / "runs", root / "legacy")
            header = "kind,selection_mode,target,voltage,voltage_measured,current_smu,current_pau,capacitance,resistance\n"
            content = header + "CV,channel,0,0,,,1e-9,1e-11,1e9\nCV,channel,0,-10,,,2e-9,8e-12,1e9\n"
            imported = service.import_files({"files":[{"name":"points.csv","content":content}]})
            result = service.analyze({"session_id":imported["session_id"],"analysis_kind":"CV"})
            self.assertEqual(result["summary"]["missing_values"], 0)
            self.assertIsNone(result["traces"][0]["points"][0]["voltage_measured"])
            self.assertIsNone(result["traces"][0]["points"][0]["current_smu"])
            # Explicit invalid optional-channel tokens and invalid C still warn.
            content = header + "CV,channel,0,0,,,1e-9,NaN,1e9\nCV,channel,0,-10,NaN,inf,2e-9,8e-12,1e9\n"
            imported = service.import_files({"files":[{"name":"points.csv","content":content}]})
            result = service.analyze({"session_id":imported["session_id"],"analysis_kind":"CV"})
            self.assertEqual(result["summary"]["missing_values"], 3)
            self.assertIsNone(result["traces"][0]["points"][0]["capacitance"])
            # Blank I–V readback/current channels retain their original warning.
            content = header + "IV,channel,0,0,,,1e-9,1e-11,1e9\n"
            imported = service.import_files({"files":[{"name":"points.csv","content":content}]})
            result = service.analyze({"session_id":imported["session_id"],"analysis_kind":"IV"})
            self.assertEqual(result["summary"]["missing_values"], 2)

    def test_iv_cv_filter_fit_csv_and_source_preservation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = AnalysisService(root / "runs", root / "legacy")
            content = "kind,selection_mode,target,voltage,capacitance,resistance,current_smu\n"
            content += "IV,channel,0,0,,,1e-9\nIV,channel,0,-60,,,2e-6\n"
            content += "".join(f"CV,row,0,{-p['voltage']},{p['capacitance']},{p['resistance']},1e-9\n" for p in fixture())
            imported = service.import_files({"files":[{"name":"points.csv","content":content}]})
            sid = imported["session_id"]
            result = service.analyze({"session_id":sid,"analysis_kind":"CV","reference_voltage":50})
            self.assertEqual(len(result["traces"]), 1)
            trace = result["traces"][0]
            self.assertEqual(trace["kind"], "CV")
            self.assertAlmostEqual(trace["cv_fit"]["vgl"], 40)
            self.assertIsNone(trace["metrics"]["k_voltage"])
            self.assertEqual(trace["metrics"]["threshold_status"], "not_applicable")
            rows = list(csv.DictReader(io.StringIO(summary_csv(result))))
            self.assertAlmostEqual(float(rows[0]["vgl_V"]), 40)
            self.assertAlmostEqual(float(rows[0]["vbulk_increment_V"]), 5)
            self.assertTrue(rows[0]["cv_reference_commit"])
            self.assertEqual(json.loads(rows[0]["cv_fit_windows_json"])[0]["name"], "gain_layer")
            iv = service.analyze({"session_id":sid,"analysis_kind":"IV"})
            self.assertEqual(len(iv["traces"]), 1)
            self.assertNotIn("cv_fit", iv["traces"][0])
            self.assertEqual(iv["cv_analysis"]["rows"], [])
            self.assertEqual(next((root / "analysis_imports").glob("*/points.csv")).read_text(), content)
            json.dumps(result, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
