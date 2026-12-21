"""Single-pad acquisition checks use fake drivers and never open instruments."""
from contextlib import nullcontext
import tempfile
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lgad_web.single_pad import ComplianceStop, run_measurement, _open_and_configure, _pau_values
from lgad_web.cv_acquisition import AcquisitionStopped


class FakeDriver:
    def __init__(self, *, current=1e-9, responses=None):
        self.voltage = 0
        self.output = 'OFF'
        self.closed = False
        self.current = current
        self.responses = list(responses or [])
        self.calls = []
        self.found_idn = 'Fake instrument'

    def set_voltage(self, value):
        self.voltage = value
        self.calls.append(('voltage', value))

    def set_voltage_ramp(self, value):
        self.calls.append(('ramp', value))
        self.voltage = value

    def set_output(self, value):
        self.output = value
        self.calls.append(('output', value))

    def get_output(self):
        self.calls.append(('output_readback', self.output))
        return self.output

    def set_dc_voltage(self, value):
        self.voltage = value

    def read(self):
        self.calls.append(('combined_read', self.voltage))
        return f'{self.voltage},{self.current}'

    def read_autorange(self):
        self.calls.append(('pau_read', self.voltage))
        return f'{self.current}A,0,{self.voltage}'

    def measure(self):
        self.calls.append(('lcr_read', self.voltage))
        return self.responses.pop(0) if self.responses else (3e-12, 2e9)

    def query(self, command):
        if command == ':MEAS:BIAS-STAT?':
            self.calls.append(('output_readback', self.output))
            return f"{0 if str(self.output).upper() == 'OFF' else 1},{self.voltage}"
        if command == ':SOUR:VOLT:STAT?':
            self.calls.append(('output_readback', self.output))
            return self.output
        if command == ':SYST:ERR?':
            return '0,"No error"'
        raise AssertionError(command)

    def close(self):
        self.closed = True


class FakeBackend:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class SinglePadHardwareTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = {
            'sweep_profile': 'manual',
            'measurement_system': 'single_pad', 'selection_mode': 'single',
            'targets': [0], 'kind': 'IV', 'sensor_name': 'SENSOR', 'campaign': 'campaign',
            'pad_name': '1', 'result_path': self.tmp.name,
            'start_voltage': 0, 'end_voltage': -2, 'voltage_step': 1,
            'return_sweep': False, 'coarse_enabled': False,
            'iterations': 2, 'integration_nplc': 1, 'settle_time': 0,
            'startup_delay': 0, 'stop_on_compliance': True,
            'current_compliance': 1e-4, 'pau_enabled': True,
            'smu_resource': 'GPIB0::18::INSTR', 'pau_resource': 'GPIB0::23::INSTR',
            'lcr_resource': 'GPIB0::6::INSTR', 'ac_level': .1, 'frequency': 1000,
            'lcr_speed': 'MED',
        }
        self.events = []
        self.stop = threading.Event()
        self.drivers = {'smu': FakeDriver(), 'pau': FakeDriver()}
        self.backend = FakeBackend()

    def run_fake(self, emit=None):
        def setup(config, drivers, backend, event, *, emit=None):
            self.assertIs(backend, self.backend)
            drivers.update(self.drivers)
        with patch('lgad_web.single_pad._hardware_session', return_value=nullcontext()), \
             patch('lgad_web.single_pad._open_and_configure', side_effect=setup), \
             patch('lgad_web.single_pad.importlib.import_module', return_value=SimpleNamespace(InstrumentBackend=lambda: self.backend)):
            run_measurement(self.config, self.stop, emit or (lambda kind, values: self.events.append((kind, values))))

    def points(self):
        return [payload for event, payload in self.events if event == 'point']

    def raw_lines(self):
        return next(Path(self.tmp.name).rglob('*.txt')).read_text().splitlines()

    def assert_shutdown(self):
        for driver in self.drivers.values():
            self.assertEqual(driver.output, 'OFF')
            self.assertEqual(driver.voltage, 0)
            self.assertTrue(driver.closed)
            self.assertTrue(any(call[0] == 'output_readback' for call in driver.calls))
        self.assertTrue(self.backend.closed)

    def test_direct_iv_averages_combined_reads_and_flushes_raw_rows(self):
        self.run_fake()
        self.assertEqual([p['voltage'] for p in self.points()], [0, -1, -2])
        self.assertTrue(all(p['samples'] == 2 and p['voltage_measured'] == p['voltage'] for p in self.points()))
        self.assertEqual(len([call for call in self.drivers['smu'].calls if call[0] == 'combined_read']), 6)
        self.assertEqual(len(self.raw_lines()), 4)
        self.assertEqual([e for e, _ in self.events].count('target_completed'), 1)
        raw = next(Path(self.tmp.name).rglob('*.txt'))
        self.assertEqual(len(raw.relative_to(Path(self.tmp.name)).parts), 4)
        self.assertIn('campaign', raw.parent.name)
        self.assertEqual(json.loads(next(Path(self.tmp.name).rglob('meta.json')).read_text())['status'], 'completed')
        self.assert_shutdown()

    def test_user_stop_keeps_flushed_point_without_completed_target(self):
        def emit(kind, values):
            self.events.append((kind, values))
            if kind == 'point':
                self.assertEqual(len(self.raw_lines()), 2)
                self.stop.set()
        self.run_fake(emit)
        self.assertEqual(len(self.points()), 1)
        self.assertNotIn('target_completed', [e for e, _ in self.events])
        meta = json.loads(next(Path(self.tmp.name).rglob('meta.json')).read_text())
        self.assertEqual(meta['status'], 'stopped')
        self.assertIn('user', meta['stop_reason'])
        self.assert_shutdown()

    def test_compliance_completes_after_saving_threshold_point_and_shutdown(self):
        self.drivers['smu'].current = .96 * self.config['current_compliance']
        with self.assertRaises(ComplianceStop):
            self.run_fake()
        self.assertEqual(len(self.points()), 1)
        self.assertEqual(len(self.raw_lines()), 2)
        self.assertFalse(self.stop.is_set())
        meta = json.loads(next(Path(self.tmp.name).rglob('meta.json')).read_text())
        self.assertEqual(meta['status'], 'completed')
        self.assertIn('95%', meta['stop_reason'])
        self.assertEqual(meta['point_count'], 1)
        self.assertEqual(meta['planned_points'], 3)
        self.assertIsNone(meta['error'])
        self.assert_shutdown()

    def test_compliance_keeps_saved_threshold_point_when_shutdown_fails(self):
        self.drivers['smu'].current = .96 * self.config['current_compliance']
        self.drivers['smu'].get_output = lambda: 'ON'
        with self.assertRaisesRegex(RuntimeError, 'Verify SMU output OFF'):
            self.run_fake()
        self.assertEqual(len(self.raw_lines()), 2)
        meta = json.loads(next(Path(self.tmp.name).rglob('meta.json')).read_text())
        self.assertEqual(meta['status'], 'failed')
        self.assertEqual(meta['point_count'], 1)
        self.assertIn('95%', meta['stop_reason'])
        self.assertIn('Verify SMU output OFF', meta['error'])

    def test_tracking_failure_saved_then_raises(self):
        self.drivers['smu'].read = lambda: '8,1e-9'
        with self.assertRaisesRegex(RuntimeError, 'tracking failure'):
            self.run_fake()
        self.assertEqual(self.points()[0]['voltage_measured'], 8)
        self.assertEqual(len(self.raw_lines()), 2)
        self.assert_shutdown()

    def test_invalid_pau_keeps_preceding_data_and_shuts_down(self):
        count = 0
        def read():
            nonlocal count
            count += 1
            return 'nanA,0,0' if count > 2 else '1e-9A,0,0'
        self.drivers['pau'].read_autorange = read
        with self.assertRaisesRegex(ValueError, 'PAU current response'):
            self.run_fake()
        self.assertEqual(len(self.points()), 1)
        self.assertEqual(len(self.raw_lines()), 2)
        self.assert_shutdown()

    def test_cv_retries_invalid_c_r_without_counting_as_average_samples(self):
        self.config.update(kind='CV', end_voltage=0)
        self.drivers = {'pau': FakeDriver(), 'lcr': FakeDriver(responses=[(-1e-30, 2e9), (2e-12, 1e9), (4e-12, 3e9)])}
        self.run_fake()
        point = self.points()[0]
        self.assertEqual(point['samples'], 2)
        self.assertIsNone(point['voltage_measured'])
        self.assertEqual(point['voltage_source'], 0)
        self.assertIn('Vsource(V)', self.raw_lines()[0])
        self.assertNotIn('voltage_measured', self.raw_lines()[0])
        self.assertAlmostEqual(point['capacitance'], 3e-12)
        self.assertEqual(point['resistance'], 2e9)
        self.assertEqual(len([call for call in self.drivers['lcr'].calls if call[0] == 'lcr_read']), 3)
        self.assert_shutdown()

    def test_shutdown_readback_failure_reports_failure_after_saving(self):
        self.drivers['smu'].get_output = lambda: 'ON'
        with self.assertRaisesRegex(RuntimeError, 'Verify SMU output OFF'):
            self.run_fake()
        self.assertEqual(len(self.points()), 3)
        self.assertTrue(self.drivers['smu'].closed)
        self.assertTrue(self.backend.closed)

    def test_stop_during_startup_produces_no_points(self):
        self.config['startup_delay'] = 10
        original = self.drivers['smu'].set_output
        def output(value):
            original(value)
            if value == 'ON':
                self.stop.set()
        self.drivers['smu'].set_output = output
        self.run_fake()
        self.assertEqual(self.points(), [])
        self.assertEqual(len(self.raw_lines()), 1)
        self.assert_shutdown()

    def test_stop_during_configuration_is_saved_as_stopped_and_shuts_down(self):
        def setup(config, drivers, backend, event, *, emit=None):
            drivers.update(self.drivers)
            event.set()
            raise AcquisitionStopped()
        with patch('lgad_web.single_pad._hardware_session', return_value=nullcontext()), \
             patch('lgad_web.single_pad._open_and_configure', side_effect=setup), \
             patch('lgad_web.single_pad.importlib.import_module', return_value=SimpleNamespace(InstrumentBackend=lambda: self.backend)):
            run_measurement(self.config, self.stop, lambda kind, values: self.events.append((kind, values)))
        meta = json.loads(next(Path(self.tmp.name).rglob('meta.json')).read_text())
        self.assertEqual(meta['status'], 'stopped')
        self.assertIsNone(meta['error'])
        self.assertEqual(meta['point_count'], 0)
        self.assert_shutdown()

    def test_cv_qc_setup_uses_shared_recovery_for_circuit_and_speed(self):
        class SetupLcr(FakeDriver):
            _inst = SimpleNamespace(address=6)
            def __init__(self):
                super().__init__()
                self.circuit = iter(['\n', '0'])
                self.speed = iter(['stale response', '2'])
            def open(self, resource, backend):
                self.backend = backend
            def initialize(self):
                pass
            def set_level(self, value):
                pass
            def set_freq(self, value):
                pass
            def write(self, command):
                self.calls.append(('write', command))
            def query(self, command):
                self.calls.append(('query', command))
                if command == ':MEAS:EQU-CCT?':
                    return next(self.circuit)
                if command == ':MEAS:SPEED?':
                    return next(self.speed)
                return super().query(command)
        lcr = SetupLcr()
        self.config.update(kind='CV', sweep_profile='qc', pau_enabled=False)
        logs = []
        with patch('lgad_web.single_pad._safe_measurement_classes', return_value=(None, None, None, lambda: lcr)), \
             patch('lgad_web.transport.resynchronize_input', return_value=True) as recover:
            _open_and_configure(self.config, {}, self.backend, self.stop,
                                emit=lambda kind, value: logs.append(value))
        self.assertEqual(recover.call_count, 2)
        self.assertEqual(lcr.calls.count(('query', ':MEAS:EQU-CCT?')), 2)
        self.assertEqual(lcr.calls.count(('query', ':MEAS:SPEED?')), 2)
        self.assertEqual(lcr.output, 'OFF')
        self.assertTrue(any('recovered' in item.get('message', '').lower() for item in logs))

    def test_disabled_pau_has_missing_readout(self):
        self.config['pau_enabled'] = False
        self.drivers = {'smu': FakeDriver()}
        self.run_fake()
        self.assertIsNone(self.points()[0]['current_pau'])
        self.assertIn('nan', self.raw_lines()[1])
        self.assert_shutdown()

    def test_pau_parser_rejects_overflow_and_invalid_voltage(self):
        for raw in ['9.9e37A,0,0', '1e-9A,0,nan', '1e-9A', 'nonsense,0,0']:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                _pau_values(raw, bias=True)

    def test_iv_compliance_readback_mismatch_prevents_output_on(self):
        class FakeSetup:
            def _initialize_smu(self):
                pass
        smu = FakeDriver()
        smu.configure_voltage_sweep = lambda plan: None
        smu.set_current_limit = lambda limit: None
        smu.get_current_limit = lambda: '0.001'
        drivers = {}
        with patch('lgad_web.single_pad._safe_measurement_classes', return_value=(FakeSetup, None, None, None)), \
             patch('lgad_web.single_pad.importlib.import_module', return_value=SimpleNamespace(open_smu=lambda resource, backend: smu)):
            with self.assertRaisesRegex(RuntimeError, 'compliance readback'):
                _open_and_configure(self.config, drivers, self.backend, self.stop)
        self.assertFalse(any(call == ('output', 'ON') for call in smu.calls))
        self.assertIs(drivers['smu'], smu)


    def test_cv_config_uses_shared_backend_and_smallest_verified_source_range(self):
        class ConfigDriver(FakeDriver):
            def __init__(self, rounded_limit=None):
                super().__init__()
                self.range = 500
                self.limit = 25e-6
                self.rounded_limit = rounded_limit

            def open(self, resource, backend):
                self.backend = backend
                self.resource = resource

            def initialize(self):
                pass

            initialize_full = initialize

            def set_rate(self, value):
                self.nplc = value

            def set_current_limit(self, value):
                self.limit = value if self.rounded_limit is None else self.rounded_limit

            def set_level(self, value):
                self.level = value

            def set_freq(self, value):
                self.frequency = value

            def write(self, command):
                self.calls.append(('write', command))
                if command.startswith(':SOUR:VOLT:RANG '):
                    self.range = float(command.split()[-1])

            def query(self, command):
                if command == ':SOUR:VOLT:RANG?':
                    return str(self.range)
                if command == ':SOUR:VOLT:ILIM?':
                    return str(self.limit)
                return super().query(command)

        self.config.update(kind='CV', current_compliance=25e-6)
        for end_voltage, expected_range in [(-5, 10), (-20, 50), (-60, 500)]:
            with self.subTest(end=end_voltage):
                self.config['end_voltage'] = end_voltage
                pau = ConfigDriver()
                lcr = ConfigDriver()
                drivers = {}
                with patch('lgad_web.single_pad._safe_measurement_classes', return_value=(None, None, lambda: pau, lambda: lcr)):
                    _open_and_configure(self.config, drivers, self.backend, self.stop)
                self.assertEqual(pau.range, expected_range)
                self.assertIs(pau.backend, self.backend)
                self.assertIs(lcr.backend, self.backend)
                self.assertEqual(pau.limit, 25e-6)
                self.assertEqual(pau.output, 'OFF')
                self.assertEqual(pau.nplc, 1)
                self.assertIn(('write', ':MEAS:SPEED MED'), lcr.calls)
                self.assertNotIn(('write', ':SYST:ERR?'), lcr.calls)

        self.config.update(end_voltage=-5, current_compliance=10e-6)
        pau = ConfigDriver(rounded_limit=25e-6)
        with patch('lgad_web.single_pad._safe_measurement_classes', return_value=(None, None, lambda: pau, ConfigDriver)):
            with self.assertRaisesRegex(RuntimeError, 'PAU compliance readback'):
                _open_and_configure(self.config, {}, self.backend, self.stop)
        self.assertEqual(pau.output, 'OFF')

        self.config.update(end_voltage=-20, current_compliance=.025)
        pau = ConfigDriver()
        with patch('lgad_web.single_pad._safe_measurement_classes', return_value=(None, None, lambda: pau, ConfigDriver)):
            with self.assertRaisesRegex(ValueError, '25 mA'):
                _open_and_configure(self.config, {}, self.backend, self.stop)
        self.assertEqual(pau.output, 'OFF')


if __name__ == '__main__':
    unittest.main()
