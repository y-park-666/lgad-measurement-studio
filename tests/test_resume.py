"""Resume preparation uses saved source files only, never an instrument transport."""
import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from lgad_web.config import normalize_config
from lgad_web.resume import prepare_resume, saved_target_id


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.run_id = "20261201-114653-abcdef01"

    def save(self, *, kind="CV", acquired=(0, 1), partial=None, finalized=(0,), iterations=1,
             duplicate=None, invalid=None, old_profile=False, config_updates=None, meta_updates=None,
             invalid_raw_group=None, extra_raw_group=None):
        directory = self.root / self.run_id
        directory.mkdir(exist_ok=True)
        config = {"measurement_system": "matrix", "kind": kind, "mode": "simulation",
                  "selection_mode": "screening", "targets": list(range(32)),
                  "sweep_profile": "manual", "start_voltage": 0, "end_voltage": -1,
                  "voltage_step": 1, "frequency": 1000, "ac_level": .1,
                  "iterations": iterations, "current_compliance": 250e-6,
                  "screening_current_channel": "smu", "pau_enabled": kind == "CV"}
        config.update(config_updates or {})
        if old_profile:
            config.pop("sweep_profile", None)
        meta = {"id": self.run_id, "status": "failed", "kind": kind, "mode": "simulation",
                "config": config, "created_at": "2026-12-01T11:46:53+09:00", "completed_count": len(finalized)}
        meta.update(meta_updates or {})
        (directory / "meta.json").write_text(json.dumps(meta))
        points, readings = [], []
        selection_mode = config["selection_mode"]
        for group in list(acquired) + ([partial] if partial is not None else []):
            voltages = ([0, -1, 0] if config.get("return_sweep") else [0, -1]) if group != partial else [0]
            if group == duplicate:
                voltages += [0, -1]
            for voltage in voltages:
                point = {"kind": kind, "selection_mode": ("row" if group < 16 else "column") if selection_mode == "screening" else selection_mode,
                         "target": group % 16 if selection_mode == "screening" else group,
                         "screening_target": group if selection_mode == "screening" else "", "voltage": voltage,
                         "current_smu": -1e-9, "current_pau": -1e-10,
                         "capacitance": 5e-12, "resistance": -1e6, "samples": iterations}
                if group == invalid:
                    point["capacitance" if kind == "CV" else "current_smu"] = "nan"
                points.append(point)
                for _ in range(iterations):
                    raw = dict(point, valid=True)
                    if group == invalid_raw_group:
                        raw["capacitance"] = "inf"
                    readings.append(raw)
        if extra_raw_group is not None:
            readings.append(next(r.copy() for r in readings if saved_target_id(r, selection_mode) == extra_raw_group))
        if readings:
            # Rejected attempts must not count toward valid averaging samples.
            readings.insert(0, dict(readings[0], valid=False, capacitance="", resistance=""))
        fields = ("kind", "selection_mode", "target", "screening_target", "voltage", "current_smu", "current_pau", "capacitance", "resistance", "samples")
        for filename, rows, names in (("points.csv", points, fields), ("readings.csv", readings, fields + ("valid",))):
            with (directory / filename).open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, names)
                writer.writeheader()
                writer.writerows(rows)
        events = []
        for group in finalized:
            if selection_mode == "channel":
                label = f"Channel {chr(65 + group // 16)}{group % 16:02d}"
            elif selection_mode == "column":
                label = f"Column {group:02d}"
            elif selection_mode == "row":
                label = f"Row {chr(65 + group)}"
            else:
                label = f"Row {chr(65 + group)}" if group < 16 else f"Column {group - 16:02d}"
            message = f"{label} acquisition completed"
            events.append(json.dumps({"message": message}))
        (directory / "events.jsonl").write_text("\n".join(events))
        return directory

    def test_preparation_preserves_original_conditions_and_complete_data_without_mutation(self):
        directory = self.save(acquired=(0, 13), finalized=(0,), iterations=2)
        before = {path.name: path.read_bytes() for path in directory.iterdir()}
        prepared = prepare_resume(self.root, self.run_id)
        config, provenance = prepared["config"], prepared["provenance"]
        self.assertEqual(config["sweep_profile"], "manual")
        self.assertEqual(config["frequency"], 1000)
        self.assertEqual((config["ac_level"], config["current_compliance"], config["iterations"]), (.1, 250e-6, 2))
        self.assertEqual(config["resume_from"], self.run_id)
        self.assertEqual(provenance["acquired_targets"], [0, 13])
        self.assertEqual(provenance["safely_finalized_targets"], [0])
        self.assertEqual(provenance["acquired_not_finalized_targets"], [13])
        self.assertEqual(provenance["reused_point_count"], 4)
        self.assertEqual(provenance["remaining_targets"], [x for x in range(32) if x not in (0, 13)])
        self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir()}, before)
        self.assertEqual(provenance["source_hashes"], {name: hashlib.sha256(data).hexdigest() for name, data in before.items()})

    def test_iv_requires_no_raw_readings_file_and_keeps_finite_signed_current(self):
        directory = self.save(kind="IV", acquired=(0, 16), finalized=(0, 16))
        (directory / "readings.csv").unlink()
        result = prepare_resume(self.root, self.run_id)
        self.assertEqual(result["provenance"]["acquired_targets"], [0, 16])
        self.assertEqual(result["provenance"]["safely_finalized_targets"], [0, 16])

    def test_partial_duplicate_and_invalid_grids_are_not_reused(self):
        for options, rejected in (({"partial": 3}, 3), ({"duplicate": 1}, 1),
                                  ({"invalid": 1}, 1), ({"invalid_raw_group": 1}, 1),
                                  ({"extra_raw_group": 1}, 1)):
            with self.subTest(options=options):
                self.save(**options)
                result = prepare_resume(self.root, self.run_id)["provenance"]
                self.assertNotIn(rejected, result["acquired_targets"])
                self.assertIn(rejected, result["remaining_targets"])

    def test_old_records_do_not_inherit_todays_qc_profile(self):
        self.save(old_profile=True)
        self.assertEqual(prepare_resume(self.root, self.run_id)["config"]["sweep_profile"], "manual")

    def test_cv_summary_must_match_saved_average_and_sample_count(self):
        for field, value in (("capacitance", "6e-12"), ("samples", "1")):
            with self.subTest(field=field):
                directory = self.save(iterations=2)
                path = directory / "points.csv"
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream)
                    names, rows = reader.fieldnames, list(reader)
                rows[-1][field] = value
                with path.open("w", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.DictWriter(stream, names)
                    writer.writeheader()
                    writer.writerows(rows)
                result = prepare_resume(self.root, self.run_id)["provenance"]
                self.assertEqual(result["acquired_targets"], [0])
                self.assertIn(1, result["remaining_targets"])

    def test_mixed_simulation_provenance_is_rejected(self):
        directory = self.save()
        path = directory / "points.csv"
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            names, rows = reader.fieldnames, list(reader)
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, names + ["simulation"])
            writer.writeheader()
            writer.writerows(dict(row, simulation="False") for row in rows)
        with self.assertRaisesRegex(ValueError, "simulation flags"):
            prepare_resume(self.root, self.run_id)

    def test_duplicate_source_headers_are_rejected(self):
        directory = self.save()
        path = directory / "points.csv"
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        lines[0] += ",voltage"
        path.write_text("\n".join(lines), encoding="utf-8-sig")
        with self.assertRaisesRegex(ValueError, "duplicate columns"):
            prepare_resume(self.root, self.run_id)

    def test_missing_raw_cv_file_does_not_claim_complete_averaging(self):
        directory = self.save()
        (directory / "readings.csv").unlink()
        with self.assertRaisesRegex(ValueError, "readings.csv"):
            prepare_resume(self.root, self.run_id)

    def test_running_wrong_kind_wrong_id_and_non_screening_sources_are_rejected(self):
        for options in ({"meta_updates": {"status": "running"}},
                        {"meta_updates": {"id": "bad"}},
                        {"meta_updates": {"kind": "IV"}},
                        {"config_updates": {"selection_mode": "single"}}):
            with self.subTest(options=options):
                self.save(**options)
                with self.assertRaises(ValueError):
                    prepare_resume(self.root, self.run_id)

    def test_all_complete_groups_cannot_be_resumed_as_an_empty_run(self):
        self.save(acquired=range(32))
        with self.assertRaisesRegex(ValueError, "every complete"):
            prepare_resume(self.root, self.run_id)

    def test_source_path_traversal_and_symlinks_are_rejected(self):
        directory = self.save()
        for run_id in ("../secret", "/etc/passwd", "", None, True, "abcdef/01"):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                prepare_resume(self.root, run_id)
        target = directory / "points.csv"
        other = self.root / "original.csv"
        target.rename(other)
        target.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "regular points.csv"):
            prepare_resume(self.root, self.run_id)

    def test_forged_resume_and_partial_screening_requests_fail_default_validation(self):
        base = {"sweep_profile": "manual", "selection_mode": "screening", "targets": [14, 15],
                "screening_current_channel": "smu"}
        for update in ({}, {"resume_from": self.run_id}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                normalize_config(dict(base, **update))
        config = normalize_config(dict(base, resume_from=self.run_id), allow_resume=True)
        self.assertEqual(config["targets"], [14, 15])
        for update in ({"resume_from": "../secret"},
                       {"measurement_system": "single_pad"}, {"cv_acquisition": "stability"}):
            values = dict(base, resume_from=self.run_id)
            values.update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                normalize_config(values, allow_resume=True)

    def test_pixel_resume_preserves_native_ids_conditions_and_all_original_targets(self):
        directory = self.save(acquired=tuple(range(8)), partial=8, finalized=tuple(range(7)), iterations=2,
                              config_updates={"selection_mode": "channel", "targets": list(range(256)),
                                              "sensor_name": "PIXEL_RESUME_TEST", "cv_calibration_status": "unverified"})
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        prepared = prepare_resume(self.root, self.run_id)
        config, provenance = prepared["config"], prepared["provenance"]
        self.assertEqual(config["selection_mode"], "channel")
        self.assertEqual(config["targets"], list(range(8, 256)))
        self.assertEqual(provenance["planned_targets"], list(range(256)))
        self.assertEqual(provenance["acquired_targets"], list(range(8)))
        self.assertEqual(provenance["safely_finalized_targets"], list(range(7)))
        self.assertEqual(provenance["acquired_not_finalized_targets"], [7])
        self.assertEqual(provenance["reused_point_count"], 16)
        self.assertEqual(config["sensor_name"], "PIXEL_RESUME_TEST")
        self.assertEqual(config["cv_calibration_status"], "unverified")
        self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, before)
        with self.assertRaises(ValueError):
            normalize_config(config)

    def test_pixel_sparse_plan_does_not_invent_unrequested_channels(self):
        self.save(acquired=(31, 255), finalized=(31,),
                  config_updates={"selection_mode": "channel", "targets": [31, 100, 255]})
        prepared = prepare_resume(self.root, self.run_id)
        self.assertEqual(prepared["config"]["targets"], [100])
        self.assertEqual(prepared["provenance"]["acquired_targets"], [31, 255])
        self.assertEqual(prepared["provenance"]["safely_finalized_targets"], [31])

    def test_pixel_return_grid_and_average_must_be_complete(self):
        self.save(acquired=(0, 1), finalized=(0,), partial=2, iterations=2,
                  config_updates={"selection_mode": "channel", "targets": [0, 1, 2], "return_sweep": True},
                  invalid_raw_group=1)
        prepared = prepare_resume(self.root, self.run_id)
        self.assertEqual(prepared["provenance"]["acquired_targets"], [0])
        self.assertEqual(prepared["provenance"]["reused_point_count"], 3)
        self.assertEqual(prepared["config"]["targets"], [1, 2])
        self.assertTrue(prepared["config"]["return_sweep"])

    def test_nested_pixel_resume_retains_full_original_scope_and_inherited_finalization(self):
        self.save(acquired=(0, 1, 2), finalized=(2,), partial=3,
                  config_updates={"selection_mode": "channel", "targets": [2, 3, 4], "resume_from": "abc123"},
                  meta_updates={"resume_provenance": {"planned_targets": [0, 1, 2, 3, 4],
                                                     "safely_finalized_targets": [0]}})
        prepared = prepare_resume(self.root, self.run_id)
        self.assertEqual(prepared["config"]["targets"], [3, 4])
        self.assertEqual(prepared["provenance"]["planned_targets"], [0, 1, 2, 3, 4])
        self.assertEqual(prepared["provenance"]["acquired_targets"], [0, 1, 2])
        self.assertEqual(prepared["provenance"]["safely_finalized_targets"], [0, 2])

    def test_pixel_nested_missing_or_invalid_scope_lineage_is_rejected(self):
        for lineage in ({}, {"planned_targets": [0, 1, 1]}, {"planned_targets": [0]},
                        {"planned_targets": [0, 256]}, {"planned_targets": [0, True]}):
            with self.subTest(lineage=lineage):
                self.save(acquired=(0,), finalized=(0,),
                          config_updates={"selection_mode": "channel", "targets": [1, 2], "resume_from": "abc123"},
                          meta_updates={"resume_provenance": lineage})
                with self.assertRaisesRegex(ValueError, "scope"):
                    prepare_resume(self.root, self.run_id)

    def test_standalone_row_and_column_identifiers_never_use_screening_offsets(self):
        for mode in ("row", "column"):
            with self.subTest(mode=mode):
                self.save(acquired=(0, 14), finalized=(14,),
                          config_updates={"selection_mode": mode, "targets": [0, 14, 15]})
                prepared = prepare_resume(self.root, self.run_id)
                self.assertEqual(prepared["config"]["targets"], [15])
                self.assertEqual(prepared["provenance"]["acquired_targets"], [0, 14])
                self.assertEqual(prepared["provenance"]["safely_finalized_targets"], [14])

    def test_pixel_saved_scope_and_calibration_markers_must_match_config(self):
        for field, value in (("selection_mode", "row"), ("target", "256"), ("screening_target", "0"),
                             ("calibration_status", "validated")):
            with self.subTest(field=field):
                directory = self.save(acquired=(0,), finalized=(0,),
                                      config_updates={"selection_mode": "channel", "targets": [0, 1]})
                path = directory / "points.csv"
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream); names, rows = list(reader.fieldnames), list(reader)
                if field not in names:
                    names.append(field)
                rows[0][field] = value
                with path.open("w", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.DictWriter(stream, names); writer.writeheader(); writer.writerows(rows)
                with self.assertRaises(ValueError):
                    prepare_resume(self.root, self.run_id)

    def test_nested_resume_counts_inherited_groups_outside_parent_planned_subset(self):
        self.save(acquired=(0, 13, 14, 16), finalized=(14, 16),
                  config_updates={"resume_from": "abcdef", "targets": list(range(14, 32))},
                  meta_updates={"resume_provenance": {"safely_finalized_targets": [0]}})
        prepared = prepare_resume(self.root, self.run_id)
        self.assertEqual(prepared["provenance"]["acquired_targets"], [0, 13, 14, 16])
        self.assertEqual(prepared["provenance"]["safely_finalized_targets"], [0, 14, 16])
        self.assertEqual(prepared["provenance"]["acquired_not_finalized_targets"], [13])
        self.assertEqual(prepared["config"]["resume_from"], self.run_id)
        self.assertNotIn(0, prepared["config"]["targets"])
        self.assertNotIn(14, prepared["config"]["targets"])


if __name__ == "__main__":
    unittest.main()
