import math
import unittest
from xml.etree import ElementTree

from lgad_web.analysis_export import _series, render_chart


class AnalysisExportTests(unittest.TestCase):
    def test_signed_linear_log_magnitude_and_missing_branch_gaps(self):
        trace = {"voltage_polarity": -1, "points": [
            {"voltage": -1, "current_smu": -1e-9, "branch": "outward", "sweep_leg": 0},
            {"voltage": 0, "current_smu": 0, "branch": "outward", "sweep_leg": 0},
            {"voltage": 2, "current_smu": 3e-9, "branch": "outward", "sweep_leg": 2}]}
        x, y = _series(trace, "iv", "smu", False)
        self.assertAlmostEqual(y[0], -0.001)
        self.assertEqual(x[0], -1)
        self.assertTrue(math.isnan(x[2]))
        self.assertAlmostEqual(y[3], 0.003)
        x, y = _series(trace, "iv", "smu", True)
        self.assertEqual(x[:2], [1, 0])
        self.assertTrue(math.isnan(x[2]))
        self.assertEqual(x[3], 2)
        self.assertAlmostEqual(y[0], 0.001)
        self.assertTrue(math.isnan(y[1]))

    def test_explicit_empty_plot_selection_is_never_all_traces(self):
        with self.assertRaisesRegex(ValueError, "Select at least one"):
            render_chart({"settings": {"selected_targets": []}, "traces": [{"label": "A00"}]})

    def test_log_iv_export_has_rounded_bias_ticks_and_scientific_current_ticks(self):
        result = {"traces": [{"label": "A00", "points": [
            {"voltage": 0, "current_smu": -1e-7},
            {"voltage": 243.2, "current_smu": -1e-4},
        ]}]}
        svg = ElementTree.fromstring(render_chart(result, "svg", chart="iv", log_y=True))
        labels = {element.text for element in svg.findall(".//{http://www.w3.org/2000/svg}text")}
        self.assertTrue({"0", "50", "100", "150", "200", "250"} <= labels)
        self.assertTrue({"1e-1", "1e+0", "1e+1", "1e+2"} <= labels)

    def test_tracking_preserves_polarity_and_inverse_c2_units(self):
        trace = {"voltage_polarity": -1, "points": [{"voltage": 5, "voltage_command": -5, "voltage_measured": .01, "capacitance": 2e-12}]}
        x, y = _series(trace, "tracking", "smu", False)
        self.assertEqual((x, y), ([5], [-.01]))
        self.assertEqual(_series(trace, "inverse_c2", "smu", False)[1], [.25])

    def test_nonpositive_capacitance_is_not_magnitude_converted_for_log(self):
        trace = {"points": [{"voltage": -1, "capacitance": -2e-12}, {"voltage": 2, "capacitance": 0}, {"voltage": 3, "capacitance": 2e-12}]}
        x, logarithmic = _series(trace, "cv", "smu", True)
        self.assertEqual(x, [-1, 2, 3])
        self.assertTrue(math.isnan(logarithmic[0]))
        self.assertTrue(math.isnan(logarithmic[1]))
        self.assertEqual(logarithmic[2], 2)
        self.assertEqual(_series(trace, "cv", "smu", False)[1], [-2, 0, 2])

    def test_cv_dual_export_labels_both_physical_units(self):
        result = {"settings": {"analysis_kind": "CV"}, "traces": [{"kind": "CV", "label": "Row A", "points": [
            {"voltage": 40, "capacitance": 10e-12}, {"voltage": 50, "capacitance": 3e-12}]}]}
        svg = render_chart(result, "svg", chart="cv_dual", log_y=False)
        self.assertIn("Capacitance (pF)".encode(), svg)
        self.assertIn("1/C² (pF⁻²)".encode(), svg)
        self.assertNotIn(b"Current threshold", svg)

    def test_group_vgl_exports_preserve_scope_and_missing_projection_cells(self):
        rows = [{"label": "Row A", "target": 0, "vgl": 49.2, "status": "provisional"}]
        columns = [{"label": "Column 00", "target": 0, "vgl": 49.4, "status": "valid"}]
        result = {"session": {"sensor_name": "OFFLINE"}, "settings": {}, "cv_analysis": {
            "rows": rows, "columns": columns, "pixels": [], "projection": {
                "values": [{"row": 0, "column": 0, "value": 49.3}],
                "warning": "MODEL ESTIMATE: not a measured individual-pad Vgl map."}}}
        for chart in ("vgl_profiles", "vgl_distribution", "vgl_projection"):
            svg = render_chart(result, "svg", chart=chart)
            self.assertIn(b"<svg", svg)
            self.assertIn(b"not", svg)
        svg = render_chart(result, "svg", chart="vgl_projection")
        self.assertIn(b"MODEL ESTIMATE", svg)
        result["settings"]["selected_targets"] = ["Row A"]
        with self.assertRaisesRegex(ValueError, "matching row and column"):
            render_chart(result, "svg", chart="vgl_projection")
        result["settings"]["selected_targets"] = []
        with self.assertRaisesRegex(ValueError, "No fitted"):
            render_chart(result, "svg", chart="vgl_distribution")

    def test_single_pad_vgl_export_and_mixed_simulation_provenance(self):
        result = {"cv_analysis": {"single": [{"label": "Pad 1", "vgl": 49.3, "status": "provisional", "simulation": True}]}}
        for chart in ("vgl_distribution", "vgl_profiles"):
            svg = render_chart(result, "svg", chart=chart)
            self.assertIn(b"Single pads", svg)
            self.assertIn(b"SIMULATION", svg)


if __name__ == "__main__":
    unittest.main()
