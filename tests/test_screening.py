"""Projection screening tests; group data must never become measured PAD data."""
import copy
from contextlib import contextmanager, redirect_stdout
import importlib
import io
import json
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

from lgad_web import hardware
from lgad_web.config import normalize_config
from lgad_web.screening import summarize_screening


def configuration(**changes):
    result = {"measurement_system": "matrix", "selection_mode": "screening",
              "targets": list(range(32)), "kind": "IV", "mode": "simulation",
              "end_voltage": -100., "screening_current_channel": "pau"}
    result.update(changes)
    return result


def group_point(mode, target, voltage=-100., value=-1e-9, **extra):
    return {"selection_mode": mode, "target": target,
            "screening_target": target + (16 if mode == "column" else 0),
            "voltage": voltage, "current_pau": value, "current_smu": -99e-9, **extra}


def full_projection(row_values=None, column_values=None, voltage=-100.):
    rows = row_values if row_values is not None else [-1e-9] * 16
    columns = column_values if column_values is not None else [-1e-9] * 16
    return [group_point("row", i, voltage, value) for i, value in enumerate(rows)] + [
        group_point("column", i, voltage, value) for i, value in enumerate(columns)]


class ScreeningSummaryTests(unittest.TestCase):
    def test_all_32_groups_remain_distinct_and_never_claim_measured_pads(self):
        points = full_projection([-v * 1e-9 for v in range(1, 17)],
                                 [-v * 1e-9 for v in range(17, 33)])
        original = copy.deepcopy(points)
        config = configuration()
        result = summarize_screening(points, config, run_id="screen-test")
        self.assertEqual(result["run_id"], "screen-test")
        self.assertEqual(result["voltage"], -100.)
        self.assertEqual(len(result["rows"]), 16)
        self.assertEqual(len(result["columns"]), 16)
        self.assertEqual([g["target"] for g in result["rows"]], list(range(16)))
        self.assertEqual([g["target"] for g in result["columns"]], list(range(16)))
        self.assertEqual(result["rows"][0]["value"], -1e-9)
        self.assertEqual(result["columns"][0]["value"], -17e-9)
        self.assertEqual(result["individual_pad_measurements"], 0)
        self.assertEqual(result["identifiability"], {"independent_projections": 31,
                         "unknown_pads": 256, "free_dimensions": 225})
        self.assertEqual((result["unit"], result["current_channel"], result["simulation"]), ("A", "pau", True))
        self.assertEqual(points, original)
        self.assertEqual(config, configuration())

    def test_missing_is_not_zero_and_no_current_channel_fallback_occurs(self):
        points = full_projection()
        points[0]["current_pau"] = None
        points[0]["current_smu"] = -999e-9
        result = summarize_screening(points, configuration())
        self.assertIsNone(result["rows"][0]["value"])
        self.assertIsNone(result["rows"][0]["magnitude"])
        self.assertTrue(all(value is None for value in result["suspect_scores"][0]))
        self.assertIsNotNone(result["suspect_scores"][1][0])
        self.assertTrue(any("missing" in warning.lower() for warning in result["warnings"]))
        smu = summarize_screening(points, configuration(screening_current_channel="smu"))
        self.assertEqual(smu["rows"][0]["value"], -999e-9)
        self.assertEqual(smu["current_channel"], "smu")

    def test_one_common_acquired_bias_is_selected_without_interpolation(self):
        points = full_projection(voltage=-80.) + full_projection(voltage=-100.)
        points = [p for p in points if not (p["selection_mode"] == "row" and p["target"] == 0 and p["voltage"] == -100.)]
        result = summarize_screening(points, configuration(), voltage=-98.)
        self.assertEqual((result["requested_voltage"], result["voltage"]), (-98., -100.))
        self.assertIsNone(result["rows"][0]["value"])
        self.assertIsNone(result["rows"][0]["voltage"])
        self.assertEqual(result["rows"][1]["voltage"], -100.)
        self.assertTrue(any("No interpolation" in warning for warning in result["warnings"]))

    def test_return_sweep_never_replaces_the_first_outward_observation(self):
        points = full_projection(voltage=-50.)
        points[0]["current_pau"] = -2e-9
        points.extend(full_projection(voltage=-100.))
        points.extend(full_projection(row_values=[-200e-9] * 16, voltage=-50.))
        result = summarize_screening(points, configuration(), voltage=-50.)
        self.assertEqual(result["rows"][0]["value"], -2e-9)
        self.assertEqual(result["rows"][0]["point_count"], 2)
        points[0]["current_pau"] = None
        result = summarize_screening(points, configuration(), voltage=-50.)
        self.assertIsNone(result["rows"][0]["value"])

    def test_legitimate_measured_zero_is_preserved_but_zero_median_has_no_scores(self):
        points = [group_point("row", 0, value=0.), group_point("column", 0)]
        result = summarize_screening(points, configuration())
        self.assertEqual((result["rows"][0]["value"], result["rows"][0]["magnitude"]), (0., 0.))
        self.assertIsNone(result["rows"][1]["value"])
        self.assertTrue(all(value is None for row in result["suspect_scores"] for value in row))
        self.assertTrue(any("No positive row median" in warning for warning in result["warnings"]))

    def test_swapped_defect_positions_with_identical_projections_remain_ambiguous(self):
        first = [[1e-9] * 16 for _ in range(16)]
        second = [[1e-9] * 16 for _ in range(16)]
        first[0][0] += 10e-9
        first[1][1] += 10e-9
        second[0][1] += 10e-9
        second[1][0] += 10e-9
        def project(matrix):
            return full_projection([-sum(row) for row in matrix],
                                   [-sum(matrix[r][c] for r in range(16)) for c in range(16)])
        a = summarize_screening(project(first), configuration())
        b = summarize_screening(project(second), configuration())
        self.assertNotEqual(first, second)
        self.assertEqual(a["suspect_scores"], b["suspect_scores"])
        candidates = [a["suspect_scores"][r][c] for r, c in ((0, 0), (0, 1), (1, 0), (1, 1))]
        self.assertTrue(all(math.isclose(value, candidates[0]) for value in candidates))
        self.assertGreater(candidates[0], a["suspect_scores"][2][2])
        self.assertEqual(a["individual_pad_measurements"], 0)
        self.assertTrue(any("identical" in warning.lower() for warning in a["warnings"]))

    def test_cv_preserves_group_capacitance_and_warns_about_nonadditivity(self):
        points = full_projection()
        for point in points:
            point["capacitance"] = 16e-12
        result = summarize_screening(points, configuration(kind="CV"))
        self.assertEqual(result["rows"][0]["value"], 16e-12)
        self.assertEqual((result["unit"], result["current_channel"]), ("F", None))
        self.assertEqual(result["individual_pad_measurements"], 0)
        self.assertTrue(any("not an isolated-pad capacitance sum" in warning for warning in result["warnings"]))

    def test_nonfinite_and_boolean_measurements_remain_unavailable(self):
        points = full_projection()
        for i, value in enumerate((math.nan, math.inf, -math.inf, True, "bad")):
            points[i]["current_pau"] = value
        result = summarize_screening(points, configuration())
        self.assertTrue(all(result["rows"][i]["value"] is None for i in range(5)))
        json.dumps(result, allow_nan=False)

    def test_empty_acquisition_is_unmeasured_not_an_all_good_matrix(self):
        result = summarize_screening([], configuration(mode="hardware"))
        self.assertIsNone(result["voltage"])
        self.assertFalse(result["simulation"])
        self.assertTrue(all(g["value"] is None for g in result["rows"] + result["columns"]))
        self.assertTrue(all(v is None for row in result["suspect_scores"] for v in row))

    def test_invalid_group_cannot_choose_a_bias_unavailable_to_all_valid_groups(self):
        points = full_projection(voltage=-100.)
        points.append(group_point("row", 16, voltage=-200.))
        result = summarize_screening(points, configuration(end_voltage=-200.))
        self.assertEqual(result["voltage"], -100.)
        self.assertTrue(all(g["value"] is not None for g in result["rows"] + result["columns"]))

    def test_finite_extreme_values_cannot_overflow_the_json_summary(self):
        rows = [-1e-300] * 16
        rows[0] = -1e300
        result = summarize_screening(full_projection(rows, [-1e-300] * 16), configuration())
        json.dumps(result, allow_nan=False)
        self.assertTrue(all(value is None or math.isfinite(value)
                            for row in result["suspect_scores"] for value in row))

    def test_non_screening_or_unassigned_iv_current_cannot_be_summarized(self):
        for change in ({"selection_mode": "row"}, {"selection_mode": "channel"},
                       {"screening_current_channel": "unassigned"}, {"screening_current_channel": "auto"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                summarize_screening(full_projection(), configuration(**change))
        for requested in (math.nan, math.inf, True):
            with self.subTest(requested=requested), self.assertRaises(ValueError):
                summarize_screening(full_projection(), configuration(), voltage=requested)


class ScreeningHardwareRoutingTests(unittest.TestCase):
    """Exercise orchestration with fake drivers; no instrument modules are opened."""

    def run_fake_screening(self, kind, *, stop_after_rows=False):
        config = normalize_config({"sweep_profile": "manual", "kind": kind, "mode": "hardware", "selection_mode": "screening",
                                   "targets": list(range(32)), "pau_enabled": False,
                                   "screening_current_channel": "smu", "end_voltage": -2})
        stop = threading.Event()
        measurement = Mock(web_shutdown_errors=[], web_point_metadata={})
        measurement.set_data_callback.side_effect = lambda callback: setattr(measurement, "callback", callback)
        smu = Mock()
        smu.get_output.return_value = "0"
        lcr = Mock()
        lcr.query.return_value = "0,0"
        runner = Mock(smu=smu)
        runner.prepare_output_directory.return_value = "/fake/shared-screening-directory"
        lifecycle = []
        events = []

        @contextmanager
        def session():
            lifecycle.append("enter")
            try:
                yield
            finally:
                lifecycle.append("exit")

        def route(mode, targets, **callbacks):
            prefix = "row" if mode == "row" else "col"
            for index, target in enumerate(targets):
                self.assertEqual(lifecycle, ["enter"])
                callbacks[f"on_{prefix}_start"](target, index, len(targets))
                measurement.callback([-2., -1e-9, -2e-9] if kind == "IV" else [-2., 16e-12, 1e9, -1e-9])
                callbacks[f"on_{prefix}_complete"](target, index, len(targets))
            if mode == "row" and stop_after_rows:
                stop.set()

        runner.measure_rows.side_effect = lambda targets, **kwargs: route("row", targets, **kwargs)
        runner.measure_col.side_effect = lambda targets, **kwargs: route("column", targets, **kwargs)
        module = SimpleNamespace(IV_sw=Mock(return_value=runner), CV_sw=Mock(return_value=runner))
        factories = (Mock(return_value=measurement), Mock(return_value=measurement), Mock(), Mock(return_value=lcr))
        with patch.object(hardware, "_hardware_session", side_effect=session) as owner, \
             patch.object(hardware.importlib, "import_module", return_value=module), \
             patch.object(hardware, "_safe_measurement_classes", return_value=factories):
            hardware.run_measurement(config, stop, lambda event, payload: events.append((event, payload)))
        owner.assert_called_once_with()
        self.assertEqual(lifecycle, ["enter", "exit"])
        runner.prepare_output_directory.assert_called_once_with("row")
        runner.measure_channel.assert_not_called()
        runner.close.assert_called_once_with()
        return events, runner

    def test_rows_then_columns_keep_32_global_ids_and_local_targets_under_one_owner(self):
        for kind in ("IV", "CV"):
            with self.subTest(kind=kind):
                events, runner = self.run_fake_screening(kind)
                runner.measure_rows.assert_called_once()
                runner.measure_col.assert_called_once()
                for event in ("target_started", "point", "target_completed"):
                    groups = [payload for name, payload in events if name == event]
                    self.assertEqual([p["screening_target"] for p in groups], list(range(32)))
                    self.assertEqual([p["target"] for p in groups], list(range(16)) * 2)
                    self.assertEqual([p["selection_mode"] for p in groups], ["row"] * 16 + ["column"] * 16)
                    if event != "point":
                        self.assertEqual([p["index"] for p in groups], list(range(32)))
                        self.assertTrue(all(p["total"] == 32 for p in groups))
                paths = [p["path"] for name, p in events if name == "result_path"]
                self.assertEqual(paths, ["/fake/shared-screening-directory"])

    def test_stop_between_axes_never_starts_columns_or_claims_their_measurement(self):
        events, runner = self.run_fake_screening("IV", stop_after_rows=True)
        runner.measure_col.assert_not_called()
        points = [p for event, p in events if event == "point"]
        self.assertEqual([p["screening_target"] for p in points], list(range(16)))
        report = summarize_screening(points, configuration(mode="hardware", end_voltage=-2.,
                                                           screening_current_channel="smu"))
        self.assertTrue(all(g["value"] is None for g in report["columns"]))
        self.assertTrue(all(value is None for row in report["suspect_scores"] for value in row))

    @unittest.skipUnless(hardware.engine_available(), "Legacy measurement checkout unavailable")
    def test_legacy_row_and_column_methods_share_directory_without_overwriting_files(self):
        # Constructors and acquisition methods are deliberately bypassed. Only
        # the legacy naming/session methods execute, against fake relays and
        # temporary text files, so this cannot discover or contact instruments.
        hardware._prepare_engine()
        Measurement = importlib.import_module("lgad_ivcv.ivcv.Measurement").Measurement
        for kind in ("IV", "CV"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                module = importlib.import_module(f"lgad_ivcv.ivcv.{kind.lower()}_sw")
                runner = getattr(module, f"{kind}_sw").__new__(getattr(module, f"{kind}_sw"))
                measurement = Measurement()
                measurement.base_path = temporary
                measurement.sensor_name = "screening_sensor"
                setattr(runner, "iv" if kind == "IV" else "cv", measurement)
                runner.swm = Mock()
                runner.dryrun = False
                runner._stop_requested = threading.Event()
                runner._close_instruments = Mock()
                written = []

                def acquire(row, column, target_label=None):
                    measurement.set_measurement_target_label(target_label)
                    measurement.row_number, measurement.col_number = row, column
                    path = Path(measurement.get_unique_file_path(measurement.make_out_file_name(prefix=kind)) + ".txt")
                    path.write_text(f"{measurement.measurement_kind}:{target_label}\n", encoding="utf-8")
                    written.append(path)

                setattr(runner, "measure_Vsweep" if kind == "IV" else "measure", acquire)
                directory = Path(runner.prepare_output_directory("row"))
                with redirect_stdout(io.StringIO()):
                    runner.measure_rows(list(range(16)), verbose=0)
                    runner.measure_col(list(range(16)), verbose=0)
                self.assertEqual(Path(measurement.get_out_dir()), directory)
                self.assertEqual(len(set(written)), 32)
                self.assertEqual(len(list(directory.glob("*.txt"))), 32)
                self.assertTrue(all(path.parent == directory for path in written))
                self.assertEqual([path.read_text().strip() for path in written],
                                 [f"ROW:{chr(65 + row)}" for row in range(16)] +
                                 [f"COLUMN:{column:02d}" for column in range(16)])
                self.assertTrue(all(f"{kind}_ROW_" in path.name for path in written[:16]))
                self.assertTrue(all(f"{kind}_COLUMN_" in path.name for path in written[16:]))
                # An existing name is preserved, and the next write gets a
                # versioned path rather than overwriting the acquired file.
                versioned = Path(measurement.get_unique_file_path(measurement.make_out_file_name(prefix=kind)) + ".txt")
                self.assertEqual(versioned.stem, written[-1].stem + "_v1")
                self.assertEqual(runner._close_instruments.call_count, 2)


if __name__ == "__main__":
    unittest.main()
