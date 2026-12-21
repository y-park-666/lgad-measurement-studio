import csv
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

from lgad_web.engine import BusyError, RunManager


class EngineTests(unittest.TestCase):
    def test_simulated_auxiliary_checks_do_not_require_qc_sensor_nominals(self):
        with patch('lgad_web.hardware.discover') as discover, patch('lgad_web.hardware.matrix_action') as matrix:
            for operation, payload in (
                ('discover', {'instrument': 'smu'}),
                ('matrix', {'action': 'status'}),
                ('matrix', {'action': 'reset'}),
            ):
                with self.subTest(operation=operation, payload=payload):
                    self.manager.auxiliary(operation, payload)
                    state = self.wait()
                    self.assertEqual(state['status'], 'idle')
                    self.assertIsNone(state['error'])
                    self.assertFalse(state['busy'])
        discover.assert_not_called()
        matrix.assert_not_called()

    def test_auxiliary_invalid_text_cannot_poison_live_state(self):
        for operation, payload in (
            ('discover', {'instrument': 'smu', 'resource': 'bad\ud800resource'}),
            ('matrix', {'action': 'status', 'matrix_uri': 'https://invalid.example'}),
        ):
            with self.assertRaises(ValueError):
                self.manager.auxiliary(operation, payload)
        self.assertFalse(self.manager.snapshot()['busy'])
        json.dumps(self.manager.snapshot(), ensure_ascii=False).encode('utf-8')

    def setUp(self):
        availability = patch.object(RunManager, 'engine_available', new_callable=PropertyMock, return_value=True)
        availability.start()
        self.addCleanup(availability.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.manager = RunManager(self.temporary.name, simulation_delay=0)

    def tearDown(self):
        self.manager.shutdown()
        self.temporary.cleanup()

    def wait(self):
        self.manager.thread.join(3)
        self.assertFalse(self.manager.thread.is_alive())
        return self.manager.snapshot()

    def test_simulation_saves_the_exact_complete_sweep_and_restores_history(self):
        with patch('lgad_web.hardware.run_measurement') as hardware:
            self.manager.start({"sweep_profile": "manual", "start_voltage": 0, "end_voltage": -2, "targets": [0, 17]})
            state = self.wait()
        hardware.assert_not_called()
        self.assertEqual(state['status'], 'completed')
        self.assertEqual(state['completed_targets'], [0, 17])
        self.assertEqual(state['point_count'], 6)
        with self.manager.result_file(state['run_id']).open(encoding='utf-8-sig') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([float(row['voltage']) for row in rows], [0, -1, -2] * 2)
        self.assertTrue(all(row['simulation'] == 'True' for row in rows))
        restored = RunManager(self.temporary.name)
        self.assertEqual(restored.snapshot()['history'][0]['point_count'], 6)
        restored.shutdown()

    def test_stop_preserves_partial_csv_and_releases_run_ownership(self):
        self.manager.simulation_delay = .01
        self.manager.start({"sweep_profile": "manual", "targets": [0, 1], "end_voltage": -100})
        deadline = time.monotonic() + 2
        while self.manager.snapshot()['point_count'] == 0 and time.monotonic() < deadline:
            time.sleep(.005)
        self.manager.stop()
        state = self.wait()
        self.assertEqual(state['status'], 'stopped')
        self.assertGreater(state['point_count'], 0)
        self.assertLess(state['point_count'], 202)
        self.assertEqual(state['completed_targets'], [])
        self.assertFalse(state['busy'])
        with self.manager.result_file(state['run_id']).open(encoding='utf-8-sig') as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), state['point_count'])

    def test_discovery_and_reset_cannot_overlap_a_measurement(self):
        self.manager.simulation_delay = .02
        self.manager.start({"sweep_profile": "manual", "end_voltage": -100})
        for operation, payload in [('discover', {'instrument': 'smu'}), ('matrix', {'action': 'reset'})]:
            with self.assertRaises(BusyError):
                self.manager.auxiliary(operation, payload)
        with self.assertRaises(BusyError):
            self.manager.start({"sweep_profile": "manual"})

    def test_reset_and_start_cannot_overlap_discovery(self):
        self.manager.hardware_enabled = True
        entered, release = threading.Event(), threading.Event()
        def fake_discover(*args):
            entered.set()
            release.wait(2)
            return {'status': 'connected', 'resource': 'FAKE', 'identity': 'FAKE'}
        with patch('lgad_web.hardware.hardware_block_reason', return_value=None), patch('lgad_web.hardware.discover', side_effect=fake_discover):
            self.manager.auxiliary('discover', {'mode': 'hardware', 'instrument': 'smu'})
            self.assertTrue(entered.wait(1))
            try:
                with self.assertRaises(BusyError):
                    self.manager.auxiliary('matrix', {'action': 'reset'})
                with self.assertRaises(BusyError):
                    self.manager.start({"sweep_profile": "manual"})
            finally:
                release.set()
                self.wait()

    def test_hardware_is_opt_in_and_desktop_owner_is_respected(self):
        with self.assertRaisesRegex(ValueError, 'disabled'):
            self.manager.start({"sweep_profile": "manual", 'mode': 'hardware'})
        self.manager.hardware_enabled = True
        with patch('lgad_web.hardware.hardware_block_reason', return_value='desktop owns instruments'):
            with self.assertRaisesRegex(BusyError, 'desktop owns'):
                self.manager.start({"sweep_profile": "manual", 'mode': 'hardware'})
        self.assertEqual(list(Path(self.temporary.name).iterdir()), [])

    def test_hardware_exception_keeps_preceding_points_as_failed_result(self):
        self.manager.hardware_enabled = True
        def failing_run(config, stop, emit):
            emit('target_started', {'target': 0, 'index': 0, 'total': 1})
            emit('point', {'target': 0, 'voltage': 0, 'current_smu': 1e-9})
            raise RuntimeError('instrument read failed')
        with patch('lgad_web.hardware.hardware_block_reason', return_value=None), patch('lgad_web.hardware.run_measurement', side_effect=failing_run):
            self.manager.start({"sweep_profile": "manual", 'mode': 'hardware'})
            state = self.wait()
        self.assertEqual(state['status'], 'failed')
        self.assertEqual(state['point_count'], 1)
        self.assertIn('instrument read failed', state['error'])
        meta = json.loads(self.manager.result_file(state['run_id'], 'meta.json').read_text())
        self.assertEqual(meta['status'], 'failed')

    def test_result_paths_cannot_escape_the_result_store(self):
        for value in ('../etc/passwd', '/', 'abc/../../foo', 'not-a-run'):
            with self.assertRaises(FileNotFoundError):
                self.manager.result_file(value)

    def test_cv_row_simulation_uses_the_same_inclusive_return_plan(self):
        self.manager.start({"sweep_profile": "manual", 'kind': 'CV', 'selection_mode': 'row', 'targets': [3], 'end_voltage': -2, 'return_sweep': True, 'pau_enabled': False})
        state = self.wait()
        self.assertEqual([point['voltage'] for point in state['points']], [0, -1, -2, -1, 0])
        self.assertEqual(state['point_index'], state['total_points'])
        self.assertTrue(all(point['current_pau'] is None and point['capacitance'] > 0 for point in state['points']))

    def test_invalid_configuration_does_not_create_output(self):
        with self.assertRaises(ValueError):
            self.manager.start({"sweep_profile": "manual", 'voltage_step': 0})
        self.assertFalse(self.manager.snapshot()['busy'])
        self.assertEqual(list(Path(self.temporary.name).iterdir()), [])

    def test_missing_legacy_engine_is_reported_without_starting_hardware(self):
        self.manager.hardware_enabled = True
        with patch.object(RunManager, 'engine_available', new_callable=PropertyMock, return_value=False):
            with self.assertRaisesRegex(ValueError, 'measurement engine'):
                self.manager.start({"sweep_profile": "manual", 'mode': 'hardware'})
        self.assertFalse(self.manager.snapshot()['busy'])
        self.assertEqual(list(Path(self.temporary.name).iterdir()), [])

    def test_thread_start_failure_rolls_back_files_and_allows_another_run(self):
        with patch.object(self.manager, '_save_meta', wraps=self.manager._save_meta) as save_meta:
            with patch('lgad_web.engine.threading.Thread.start', side_effect=RuntimeError('thread allocation failed')):
                with self.assertRaisesRegex(RuntimeError, 'thread allocation failed'):
                    self.manager.start({"sweep_profile": "manual", 'end_voltage': -1})
        self.assertEqual([call.args[0] for call in save_meta.call_args_list], ['starting', 'failed'])
        state = self.manager.snapshot()
        self.assertFalse(state['busy'])
        self.assertIsNone(state['operation'])
        self.assertEqual(state['status'], 'failed')
        self.assertIsNone(self.manager.thread)
        self.assertIsNone(self.manager._point_file)
        self.assertIsNone(self.manager._log_file)
        metadata = json.loads(self.manager.result_file(state['run_id'], 'meta.json').read_text())
        self.assertEqual(metadata['status'], 'failed')
        self.manager.start({"sweep_profile": "manual", 'end_voltage': -1})
        self.assertEqual(self.wait()['status'], 'completed')

    def test_auxiliary_thread_start_failure_releases_ownership(self):
        with patch('lgad_web.engine.threading.Thread.start', side_effect=RuntimeError('auxiliary thread failed')):
            with self.assertRaisesRegex(RuntimeError, 'auxiliary thread failed'):
                self.manager.auxiliary('discover', {'instrument': 'smu'})
        state = self.manager.snapshot()
        self.assertFalse(state['busy'])
        self.assertIsNone(state['operation'])
        self.assertEqual(state['status'], 'failed')
        self.assertIsNone(self.manager.thread)
        self.manager.start({"sweep_profile": "manual", 'end_voltage': -1})
        self.assertEqual(self.wait()['status'], 'completed')

    def test_unexpected_metadata_failure_releases_busy_and_recorders(self):
        failures = (
            UnicodeEncodeError('utf-8', '\ud800', 0, 1, 'surrogates not allowed'),
            RuntimeError('metadata unavailable'),
        )
        for failure in failures:
            with self.subTest(exception=type(failure).__name__):
                with patch.object(self.manager, '_save_meta', side_effect=failure):
                    with self.assertRaises(type(failure)):
                        self.manager.start({"sweep_profile": "manual", 'end_voltage': -1})
                state = self.manager.snapshot()
                self.assertFalse(state['busy'])
                self.assertEqual(state['status'], 'failed')
                self.assertIsNone(self.manager._point_file)
                self.assertIsNone(self.manager._log_file)
                self.manager.start({"sweep_profile": "manual", 'end_voltage': -1})
                self.assertEqual(self.wait()['status'], 'completed')

    def test_recorder_close_failure_attempts_both_closes_and_preserves_csv(self):
        recorders = []

        class Recorder:
            def __init__(self, handle, fail):
                self.handle = handle
                self.fail = fail
                self.close_calls = 0

            def __getattr__(self, name):
                return getattr(self.handle, name)

            def close(self):
                self.close_calls += 1
                self.handle.close()
                if self.fail:
                    raise OSError('recorder flush failed')

        def simulate_one_point_then_inject_close_failure():
            self.manager.emit('target_started', {'target': 0, 'index': 0, 'total': 1})
            self.manager.emit('point', {'target': 0, 'voltage': 0, 'current_smu': 1e-9})
            recorders.extend((Recorder(self.manager._point_file, True), Recorder(self.manager._log_file, False)))
            self.manager._point_file, self.manager._log_file = recorders

        with patch.object(self.manager, '_simulate', side_effect=simulate_one_point_then_inject_close_failure):
            self.manager.start({"sweep_profile": "manual", 'end_voltage': -1})
            state = self.wait()
        self.assertEqual([recorder.close_calls for recorder in recorders], [1, 1])
        self.assertTrue(all(recorder.closed for recorder in recorders))
        self.assertFalse(state['busy'])
        self.assertEqual(state['status'], 'failed')
        self.assertIn('recorder flush failed', state['error'])
        with self.manager.result_file(state['run_id']).open(encoding='utf-8-sig') as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), 1)
        self.manager.start({"sweep_profile": "manual", 'end_voltage': -1})
        self.assertEqual(self.wait()['status'], 'completed')

    def test_corrupt_history_entries_are_skipped_without_blocking_new_runs(self):
        entries = {'a': [], 'b': {'status': 'completed'}, 'c': {'id': 'wrong-directory', 'created_at': '2026-11-11'}}
        for directory, metadata in entries.items():
            path = Path(self.temporary.name) / directory
            path.mkdir()
            (path / 'meta.json').write_text(json.dumps(metadata))
        restored = RunManager(self.temporary.name, simulation_delay=0)
        try:
            self.assertEqual(restored.snapshot()['history'], [])
            restored.start({"sweep_profile": "manual", 'end_voltage': -1})
            restored.thread.join(3)
            self.assertFalse(restored.thread.is_alive())
            self.assertEqual(restored.snapshot()['status'], 'completed')
            self.assertEqual(len(restored.snapshot()['history']), 1)
        finally:
            restored.shutdown()
