import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from lgad_web.engine import RunManager
from lgad_web.server import LocalServer


class ApiTests(unittest.TestCase):
    def test_qc_default_requires_nominals_before_planning_or_starting(self):
        status, response = self.request('GET', '/api/config')
        self.assertEqual(status, 200)
        from lgad_web.hardware import LCR_SETUP_RECOVERY_POLICY
        self.assertEqual(response['cv_setup_recovery_policy'], LCR_SETUP_RECOVERY_POLICY)
        self.assertEqual(response['transport_recovery_policy'], 'verified-idn-lcr-lf-v3')
        self.assertEqual(response['lcr_command_termination_policy'], 'lf-plus-eoi-v1')
        defaults = response['defaults']
        self.assertEqual(defaults['sweep_profile'], 'qc')
        self.assertEqual(defaults['frequency'], 10000)
        self.assertIsNone(defaults['qc_ufd'])
        for endpoint in ('/api/plan', '/api/start'):
            status, response = self.request('POST', endpoint, {})
            self.assertEqual(status, 400)
            self.assertIn('qc_ufd', response['error'])
            self.assertFalse(self.manager.snapshot()['busy'])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        static = root / 'static'
        static.mkdir()
        (static / 'index.html').write_text('<title>LGAD</title>')
        (static / 'resistance.html').write_text('<title>DC resistance</title>')
        self.manager = RunManager(root / 'runs', simulation_delay=0)
        self.server = LocalServer(('127.0.0.1', 0), self.manager, static)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port
        _, config = self.request('GET', '/api/config')
        self.token = config['csrf_token']

    def tearDown(self):
        self.manager.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.directory.cleanup()

    def request(self, method, path, payload=None, headers=None, *, raw=False):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        actual_headers = dict(headers or {})
        body = None if payload is None else json.dumps(payload)
        if body is not None:
            actual_headers.setdefault('Content-Type', 'application/json')
            actual_headers.setdefault('X-LGAD-Token', getattr(self, 'token', ''))
        connection.request(method, path, body, actual_headers)
        response = connection.getresponse()
        content = response.read()
        status = response.status
        connection.close()
        return status, content if raw else json.loads(content)

    def test_end_to_end_measurement_and_download(self):
        status, initial = self.request('POST', '/api/start', {"sweep_profile": "manual", 'end_voltage': -2})
        self.assertEqual(status, 202)
        self.manager.thread.join(2)
        status, state = self.request('GET', '/api/state')
        self.assertEqual(state['status'], 'completed')
        status, csv_data = self.request('GET', f"/api/results/{state['run_id']}/download", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'current_smu', csv_data)
        self.assertEqual(len(csv_data.decode('utf-8-sig').splitlines()), 4)

    def test_foreign_origin_host_and_missing_csrf_are_rejected(self):
        status, _ = self.request('POST', '/api/start', {"sweep_profile": "manual"}, {'Origin': 'https://foreign.example'})
        self.assertEqual(status, 403)
        status, _ = self.request('POST', '/api/start', {"sweep_profile": "manual"}, {'X-LGAD-Token': 'invalid'})
        self.assertEqual(status, 403)
        status, _ = self.request('GET', '/api/config', headers={'Host': 'foreign.example'})
        self.assertEqual(status, 403)
        self.assertFalse(self.manager.snapshot()['busy'])

    def test_config_errors_are_json_and_do_not_start_a_measurement(self):
        status, result = self.request('POST', '/api/start', {"sweep_profile": "manual", 'start_voltage': 20})
        self.assertEqual(status, 400)
        self.assertIn('error', result)
        status, result = self.request('POST', '/api/start', {"sweep_profile": "manual", 'mode': 'hardware'})
        self.assertEqual(status, 400)
        self.assertFalse(self.manager.snapshot()['busy'])

    def test_resistance_workspace_and_simulation(self):
        status, page = self.request('GET', '/resistance', raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'DC resistance', page)
        status, availability = self.request('GET', '/api/resistance/status')
        self.assertEqual(status, 200)
        self.assertFalse(availability['hardware_allowed'])
        self.assertTrue(availability['simulation_allowed'])
        endpoint = '/api/resistance/measure'
        self.assertEqual(self.request('POST', endpoint, {}, {'X-LGAD-Token': 'invalid'})[0], 403)
        self.assertEqual(self.request('POST', endpoint, {'mode': 'hardware'})[0], 400)

        status, result = self.request('POST', endpoint, {'mode': 'simulation', 'samples': 3})
        self.assertEqual(status, 200)
        self.assertEqual(result['mode'], 'simulation')
        self.assertEqual(result['valid_count'], 3)
        self.assertEqual(len(result['readings']), 3)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(Path(result['result_path']).parent, Path(availability['default_result_directory']))
        self.assertTrue(Path(result['result_csv_path']).is_file())

        selected = Path(self.directory.name) / 'NPLUS results'
        status, result = self.request('POST', endpoint, {
            'kind': 'ac_bias', 'mode': 'simulation', 'samples': 2, 'result_path': str(selected),
        })
        self.assertEqual(status, 200)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual([group['bias_requested_v'] for group in result['groups']], [0.0, 0.5])
        self.assertEqual(Path(result['result_path']).parent, selected)
        metadata = json.loads(Path(result['result_json_path']).read_text(encoding='utf-8'))
        self.assertEqual(metadata['groups'], result['groups'])

    def test_hardware_resistance_excludes_other_operations(self):
        self.manager.hardware_enabled = True
        entered = threading.Event()
        release = threading.Event()
        responses = []

        def acquire(payload, *, allow_hardware=False, before_measure, on_reading):
            if not allow_hardware:
                raise AssertionError('Hardware control was not passed to the resistance backend.')
            before_measure()
            entered.set()
            if not release.wait(2):
                raise TimeoutError('The concurrency check did not release the fake instrument.')
            return {'mode': payload['mode']}

        endpoint = '/api/resistance/measure'
        payload = {'mode': 'hardware', 'direct_connection_confirmed': True}
        with patch('lgad_web.hardware.engine_available', return_value=True), \
             patch('lgad_web.hardware.hardware_block_reason', return_value=None), \
             patch('lgad_web.resistance.create_resistance_result', side_effect=acquire):
            request = threading.Thread(target=lambda: responses.append(self.request('POST', endpoint, payload)))
            request.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertEqual(self.manager.snapshot()['operation'], 'resistance')
                self.assertEqual(self.request('POST', endpoint, payload)[0], 409)
                self.assertEqual(self.request('POST', '/api/start',
                                              {'sweep_profile': 'manual', 'end_voltage': -2})[0], 409)
                self.assertFalse(self.request('GET', '/api/resistance/status')[1]['hardware_allowed'])
            finally:
                release.set()
                request.join(3)
        self.assertEqual(len(responses), 1)
        status, result = responses[0]
        self.assertEqual((status, result['mode'], result['status']), (200, 'hardware', 'completed'))
        self.assertFalse(self.manager.snapshot()['busy'])

    def test_resistance_failure_retains_the_readings_already_saved(self):
        self.manager.hardware_enabled = True
        partial = {'kind': 'ac_bias', 'mode': 'hardware', 'groups': [{
            'bias_requested_v': 0.0, 'bias_setpoint_v': 0.0,
            'readings': [{'index': 1, 'resistance_ohm': 3.0, 'status': 'ok', 'raw': '+3,'}],
        }]}

        def acquire(payload, *, allow_hardware, before_measure, on_reading):
            before_measure()
            on_reading(partial)
            raise RuntimeError('The 0.5 V setpoint was not confirmed.')

        with patch('lgad_web.hardware.engine_available', return_value=True), \
             patch('lgad_web.hardware.hardware_block_reason', return_value=None), \
             patch('lgad_web.resistance.create_resistance_result', side_effect=acquire):
            status, result = self.request('POST', '/api/resistance/measure', {
                'kind': 'ac_bias', 'mode': 'hardware', 'direct_connection_confirmed': True,
            })
        self.assertEqual((status, result['status']), (200, 'failed'))
        self.assertIn('not confirmed', result['error'])
        self.assertEqual(result['groups'], partial['groups'])
        csv = Path(result['result_csv_path']).read_text(encoding='utf-8-sig')
        self.assertIn('failed,0.0,0.0,,1,3.0,ok', csv)
        self.assertFalse(self.manager.snapshot()['busy'])

    def test_static_ui_is_served_and_traversal_does_not_expose_source(self):
        status, content = self.request('GET', '/', raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b'LGAD', content)
        status, _ = self.request('GET', '/%2e%2e/lgad_web/server.py')
        self.assertEqual(status, 404)

    def test_stop_on_idle_is_idempotent(self):
        for _ in range(2):
            status, state = self.request('POST', '/api/stop', {})
            self.assertEqual(status, 202)
            self.assertEqual(state['status'], 'idle')

    def test_open_result_directory_only_launches_existing_local_folders(self):
        path = Path(self.directory.name) / 'Results with spaces'
        path.mkdir()
        endpoint = '/api/open-result-directory'
        with patch('lgad_web.server.shutil.which', return_value='/usr/bin/gio'), \
             patch('lgad_web.server.subprocess.run') as launch:
            for invalid_path in ('./relative', str(path / 'missing'), str(path.parent / 'static/index.html')):
                status, _ = self.request('POST', endpoint, {'result_path': invalid_path})
                self.assertEqual(status, 400)
            status, _ = self.request('POST', endpoint, {'result_path': str(path)}, {'X-LGAD-Token': 'invalid'})
            self.assertEqual(status, 403)
            launch.assert_not_called()

            status, body = self.request('POST', endpoint, {'result_path': str(path)})
            self.assertEqual((status, body), (200, {'ok': True}))
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0], ['/usr/bin/gio', 'open', str(path.resolve())])


if __name__ == '__main__':
    unittest.main()
