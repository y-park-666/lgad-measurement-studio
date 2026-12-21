import json
from pathlib import Path
import unittest

from lgad_web.config import DEFAULTS, normalize_config, voltage_plan


class ConfigurationTests(unittest.TestCase):
    def test_single_pad_cv_limits_accept_ui_unit_conversion_roundoff_only(self):
        for limit in (25e-6, 250e-6, 2.5e-3, 25e-3):
            config = normalize_config({"sweep_profile": "manual", "measurement_system": "single_pad", "kind": "CV",
                                       "end_voltage": -5, "current_compliance": limit * (1 - 1e-16)})
            self.assertEqual(config["current_compliance"], limit)
        for limit in (10e-6, 24.99e-6, 1e-3):
            with self.assertRaises(ValueError):
                normalize_config({"sweep_profile": "manual", "measurement_system": "single_pad", "kind": "CV", "current_compliance": limit})
        with self.assertRaises(ValueError):
            normalize_config({"sweep_profile": "manual", "measurement_system": "single_pad", "kind": "CV", "end_voltage": -50, "current_compliance": 25e-3})

    def test_defaults_are_independent_and_json_serializable(self):
        first = normalize_config({"sweep_profile": "manual"})
        first["targets"].append(2)
        second = normalize_config({"sweep_profile": "manual"})
        self.assertEqual(second["targets"], [0])
        self.assertEqual(DEFAULTS["targets"], [0])
        json.dumps(second, allow_nan=False)

    def test_coarse_sweep_includes_endpoint_without_overshoot(self):
        config = normalize_config({"sweep_profile": "manual", "end_voltage": -10, "voltage_step": 3})
        self.assertEqual(voltage_plan(config), [0, -3, -6, -9, -10])
        config = normalize_config({"sweep_profile": "manual", "start_voltage": -10, "end_voltage": -1, "voltage_step": 4})
        self.assertEqual(voltage_plan(config), [-10, -6, -2, -1])

    def test_decimal_step_has_no_duplicate_or_inexact_endpoint(self):
        config = normalize_config({"sweep_profile": "manual", "end_voltage": -1, "voltage_step": 0.1})
        self.assertEqual(voltage_plan(config), [0, -0.1, -0.2, -0.3, -0.4, -0.5, -0.6, -0.7, -0.8, -0.9, -1])

    def test_return_sweep_reaches_zero_even_when_start_is_nonzero(self):
        config = normalize_config({"sweep_profile": "manual", "start_voltage": -10, "end_voltage": -20, "voltage_step": 3, "return_sweep": True})
        self.assertEqual(voltage_plan(config), [-10, -13, -16, -19, -20, -17, -14, -11, -8, -5, -2, 0])
        self.assertEqual(voltage_plan(normalize_config({"sweep_profile": "manual", "start_voltage": -1, "end_voltage": -1, "return_sweep": True})), [-1, 0])

    def test_targets_are_sorted_deduplicated_and_mode_bounded(self):
        self.assertEqual(normalize_config({"sweep_profile": "manual", "targets": [255, 0, 2, 2]})["targets"], [0, 2, 255])
        for selection_mode, targets in (("row", [16]), ("column", [-1]), ("channel", [256]), ("channel", [True]), ("channel", [1.0]), ("channel", [])):
            with self.subTest(selection_mode=selection_mode, targets=targets):
                with self.assertRaises(ValueError):
                    normalize_config({"sweep_profile": "manual", "selection_mode": selection_mode, "targets": targets})

    def test_nonfinite_and_boolean_numeric_values_are_rejected(self):
        for field in ("start_voltage", "end_voltage", "voltage_step", "current_compliance", "ac_level", "frequency"):
            for value in (float("nan"), float("inf"), "-inf", True):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ValueError):
                        normalize_config({"sweep_profile": "manual", field: value})

    def test_voltages_and_scalar_ranges_are_checked(self):
        for values in ({"end_voltage": 1}, {"start_voltage": -1001}, {"voltage_step": 0}, {"current_compliance": 0}, {"current_compliance": 2}, {"frequency": 0}, {"ac_level": 11}):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    normalize_config({"sweep_profile": "manual", **values})

    def test_cv_without_pau_uses_current_software_limit(self):
        with self.assertRaises(ValueError):
            normalize_config({"sweep_profile": "manual", "kind": "CV", "pau_enabled": False})
        config = normalize_config({"sweep_profile": "manual", "kind": "CV", "pau_enabled": False, "end_voltage": -40})
        self.assertEqual(config["end_voltage"], -40)

    def test_hardware_requires_explicit_instrument_resources(self):
        for values in ({"mode": "hardware", "smu_resource": ""}, {"mode": "hardware", "kind": "CV", "lcr_resource": None}, {"mode": "hardware", "pau_resource": None}):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    normalize_config({"sweep_profile": "manual", **values})

    def test_sensor_name_cannot_escape_result_directory(self):
        for name in ("", ".", "..", "../sensor", "/sensor", "sensor\\child", "a\x00b", "\nsensor", "a\x85b", ",description", "..,description"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    normalize_config({"sweep_profile": "manual", "sensor_name": name})
        self.assertEqual(normalize_config({"sweep_profile": "manual", "sensor_name": "센서_01,dark"})["sensor_name"], "센서_01,dark")

    def test_result_path_must_be_absolute_and_expands_user(self):
        with self.assertRaises(ValueError):
            normalize_config({"sweep_profile": "manual", "result_path": "relative/path"})
        with self.assertRaises(ValueError):
            normalize_config({"sweep_profile": "manual", "result_path": "~lgad_user_that_does_not_exist/measurements"})
        self.assertEqual(normalize_config({"sweep_profile": "manual", "result_path": "~/measurements"})["result_path"], str(Path.home() / "measurements"))

    def test_lone_unicode_surrogates_are_rejected_before_file_creation(self):
        for field, value in (
            ("sensor_name", "sensor\ud800name"),
            ("sensor_name", "sensor\udfffname"),
            ("result_path", "/tmp/\ud800"),
            ("matrix_uri", "ws://\ud800:8765"),
            ("smu_resource", "GPIB0::\ud800::INSTR"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    normalize_config({"sweep_profile": "manual", field: value})

    def test_invalid_uri_and_unknown_fields_rejected(self):
        for uri in ("https://localhost", "ws://", "ws://host:99999", "ws://bad host:8765", "ws://host/#fragment"):
            with self.subTest(uri=uri):
                with self.assertRaises(ValueError):
                    normalize_config({"sweep_profile": "manual", "matrix_uri": uri})
        with self.assertRaises(ValueError):
            normalize_config({"sweep_profile": "manual", "unexpected": True})

    def test_measurement_budget_is_enforced(self):
        with self.assertRaisesRegex(ValueError, "20,000"):
            normalize_config({"sweep_profile": "manual", "end_voltage": -1000, "voltage_step": 0.1, "return_sweep": True})
        with self.assertRaisesRegex(ValueError, "1,000,000"):
            normalize_config({"sweep_profile": "manual", "end_voltage": -1000, "voltage_step": 0.1, "targets": list(range(256))})


if __name__ == "__main__":
    unittest.main()
