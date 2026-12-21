"""Direct single-pad acquisition using the browser's instrument drivers.

Importing this module is hardware independent. The loop shares the matrix
workspace's exclusive hardware session but never opens the switching matrix.
Timing, averaging and integration settings are explicit and recorded by the
caller. Raw rows are appended and flushed, including an early compliance row.
"""
from __future__ import annotations

from datetime import datetime
import importlib
import math
import json
from pathlib import Path
import re
import time
import uuid

from .config import voltage_plan
from .hardware import _hardware_session, _require_smu_output_off, _safe_measurement_classes, _configure_lcr_parallel, _configure_lcr_speed, _require_lcr_bias_off, LCR_SETUP_RECOVERY_POLICY
from .cv_acquisition import AcquisitionStopped
from .sweep import acquisition_schedule, RateController, SweepStopped
from .transport import TransportSyncError


class ComplianceStop(RuntimeError):
    """A requested current threshold ended a saved, otherwise valid sweep."""


_NUMBER = re.compile(r"^\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*(?:A)?\s*$")
_OFF = {"0", "+0", "OFF"}


def _finite(value, label):
    try:
        number = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid {label} reading: {value!r}.") from exc
    if not math.isfinite(number) or abs(number) >= 1e30 or number == -1e-30:
        raise ValueError(f"Invalid {label} reading: {value!r}.")
    return number


def _pau_values(raw, *, bias=False):
    fields = str(raw).strip().split(',')
    if len(fields) < 3:
        raise ValueError(f"Invalid PAU response: {raw!r}.")
    match = _NUMBER.fullmatch(fields[0])
    if match is None:
        raise ValueError(f"Invalid PAU current response: {raw!r}.")
    current = _finite(match.group(1), 'PAU current')
    voltage = _finite(fields[-1], 'PAU bias') if bias else None
    return current, voltage


def _require_bias_off(driver, label):
    if label == 'LCR':
        return _require_lcr_bias_off(driver)
    reply = driver.query(':SOUR:VOLT:STAT?') if label == 'PAU' else driver.get_output()
    if str(reply).strip().upper() not in _OFF:
        raise RuntimeError(f"Expected {label} bias output OFF, received {reply!r}.")


def _check_errors(driver, label):
    reply = str(driver.query(':SYST:ERR?')).strip()
    try:
        code = int(reply.split(',', 1)[0])
    except ValueError as exc:
        raise RuntimeError(f"Invalid {label} error response: {reply!r}.") from exc
    if code:
        raise RuntimeError(f"{label} configuration failed: {reply}")


def _close_all(drivers, backend):
    errors = []
    for name, driver in reversed(list(drivers.items())):
        try:
            driver.close()
        except Exception as exc:
            errors.append(f"Close {name}: {exc}")
    if backend is not None:
        try:
            backend.close()
        except Exception as exc:
            errors.append(f"Close instrument backend: {exc}")
    return errors


def _shutdown(config, drivers, rate=None):
    """Try every shutdown action and retain each failed command/readback."""
    actions = []
    smu, pau, lcr = (drivers.get(name) for name in ('smu', 'pau', 'lcr'))
    if smu is not None:
        ramp = (('Rate-limited SMU return to 0 V', lambda: rate.move(0, smu.set_voltage, shutdown=True)),) if rate and config['kind'] == 'IV' else (
            ('Ramp SMU to 0 V', lambda: smu.set_voltage_ramp(0)),
            ('Set SMU to 0 V', lambda: smu.set_voltage(0)),)
        actions.extend((*ramp,
            ('Turn SMU output OFF', lambda: smu.set_output('OFF')),
            ('Verify SMU output OFF', lambda: _require_smu_output_off(smu)),
        ))
    if pau is not None:
        actions.extend((
            ('Set PAU to 0 V', lambda: rate.move(0, pau.set_voltage, shutdown=True) if rate and config['kind'] == 'CV' else pau.set_voltage(0)),
            ('Turn PAU source OFF', lambda: pau.set_output('OFF')),
            ('Verify PAU source OFF', lambda: _require_bias_off(pau, 'PAU')),
        ))
    if lcr is not None:
        actions.extend((
            ('Set LCR bias to 0 V', lambda: lcr.set_dc_voltage(0)),
            ('Turn LCR bias OFF', lambda: lcr.set_output('OFF')),
            ('Verify LCR bias OFF', lambda: _require_bias_off(lcr, 'LCR')),
        ))
    errors = []
    for label, action in actions:
        try:
            action()
        except Exception as exc:
            errors.append(f'{label}: {exc}')
    return errors


def _open_and_configure(config, drivers, backend, stop_event, *, emit=None):
    SafeIV, _, Safe6487, StrictLCR = _safe_measurement_classes()
    if config['kind'] == 'IV':
        smu_module = importlib.import_module('lgad_ivcv.inst.smu')
        smu = smu_module.open_smu(config['smu_resource'], backend=backend)
        drivers['smu'] = smu
        _require_smu_output_off(smu)
        setup = SafeIV()
        setup.smu = smu
        setup.current_compliance = config['current_compliance']
        setup._initialize_smu()
        smu.configure_voltage_sweep(voltage_plan(config))
        smu.set_current_limit(config['current_compliance'])
        actual_limit = _finite(smu.get_current_limit(), 'SMU current compliance')
        if not math.isclose(actual_limit, config['current_compliance'], rel_tol=1e-4):
            raise RuntimeError(f"SMU compliance readback {actual_limit:g} A does not match requested {config['current_compliance']:g} A.")
        smu.write(f":SENS:CURR:NPLC {config['integration_nplc']}")
        if config.get('sweep_profile') == 'qc':
            actual_nplc = _finite(smu.query(':SENS:CURR:NPLC?'), 'SMU integration time')
            if not math.isclose(actual_nplc, config['integration_nplc'], rel_tol=1e-4):
                raise RuntimeError('SMU integration-time readback does not match the requested NPLC.')
        _check_errors(smu, 'SMU')
    else:
        lcr = StrictLCR()
        drivers['lcr'] = lcr
        lcr.open(config['lcr_resource'], backend=backend)
        _require_bias_off(lcr, 'LCR')
        lcr.initialize()
        lcr.set_output('OFF')
        lcr.set_dc_voltage(0)
        lcr.set_level(config['ac_level'])
        lcr.set_freq(config['frequency'])
        if config.get('sweep_profile') == 'qc':
            _configure_lcr_parallel(lcr, emit=emit, stop_event=stop_event)
            _configure_lcr_speed(lcr, config['lcr_speed'], emit=emit, stop_event=stop_event)
        else:
            lcr.write(f":MEAS:SPEED {config['lcr_speed']}")
    if config['pau_enabled'] and not stop_event.is_set():
        pau = Safe6487()
        drivers['pau'] = pau
        pau.open(config['pau_resource'], backend=backend)
        _require_bias_off(pau, 'PAU')
        if config['kind'] == 'CV':
            pau.initialize_full()
        else:
            pau.initialize()
        pau.set_output('OFF')
        pau.set_voltage(0)
        pau.set_rate(config['integration_nplc'])
        if config['kind'] == 'CV':
            peak = max(abs(value) for value in voltage_plan(config))
            source_range = next((limit for limit in (10, 50, 500) if peak <= limit), None)
            if source_range is None:
                raise ValueError('The Keithley 6487 source range is limited to 500 V.')
            if config['current_compliance'] > .0025 and source_range > 10:
                raise ValueError('The 6487 25 mA source limit requires the 10 V range.')
            pau.write(f':SOUR:VOLT:RANG {source_range}')
            actual_range = _finite(pau.query(':SOUR:VOLT:RANG?'), 'PAU source range')
            if not math.isclose(actual_range, source_range, rel_tol=1e-4):
                raise RuntimeError(f'PAU source range readback {actual_range:g} V does not match requested {source_range:g} V.')
            pau.set_current_limit(config['current_compliance'])
            actual_limit = _finite(pau.query(':SOUR:VOLT:ILIM?'), 'PAU current compliance')
            if not math.isclose(actual_limit, config['current_compliance'], rel_tol=1e-4):
                raise RuntimeError(f"PAU compliance readback {actual_limit:g} A does not match requested {config['current_compliance']:g} A. Select a supported 6487 source-current limit.")
        _check_errors(pau, 'PAU')
        _require_bias_off(pau, 'PAU')


def _prepare_output(config):
    now = datetime.now().astimezone()
    parent = Path(config['result_path']) / now.strftime('%Y-%m-%d') / config['sensor_name']
    directory = parent / f"{config['kind']}_SINGLE_{now.strftime('%Y-%m-%dT%H%M%S')}_{config['campaign']}_{uuid.uuid4().hex[:8]}"
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def _read_iv(config, drivers, stop_event):
    samples = []
    for _ in range(config['iterations']):
        if stop_event.is_set():
            return None
        raw = str(drivers['smu'].read()).strip().split(',')
        if len(raw) != 2:
            raise ValueError(f'Expected SMU voltage,current response; received {raw!r}.')
        measured_voltage = _finite(raw[0], 'SMU voltage')
        current_smu = _finite(raw[1], 'SMU current')
        current_pau = _pau_values(drivers['pau'].read_autorange())[0] if 'pau' in drivers else None
        samples.append((measured_voltage, current_smu, current_pau))
    result = {'voltage_measured': sum(row[0] for row in samples) / len(samples),
              'current_smu': sum(row[1] for row in samples) / len(samples),
              'current_pau': sum(row[2] for row in samples) / len(samples) if 'pau' in drivers else None,
              'samples': len(samples)}
    return result


def _read_cv(config, drivers, stop_event):
    samples = []
    for _ in range(config['iterations']):
        if stop_event.is_set():
            return None
        current, source_voltage = _pau_values(drivers['pau'].read_autorange(), bias=True)
        last_error = None
        for attempt in range(10):
            if stop_event.is_set():
                return None
            try:
                values = drivers['lcr'].measure()
                if len(values) != 2:
                    raise ValueError('The LCR response must contain exactly C and R.')
                capacitance, resistance = (_finite(value, 'LCR C/R') for value in values)
                break
            except TransportSyncError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt == 9:
                    raise RuntimeError('LCR reading failed after 10 attempts.') from last_error
                if stop_event.wait(.1):
                    return None
        samples.append((source_voltage, current, capacitance, resistance))
    # FORM:ELEM VSO reports 6487 voltage-source data, not an independent
    # terminal-voltage ADC measurement. Preserve that distinction in exports.
    return {'voltage_measured': None,
            'voltage_source': sum(row[0] for row in samples) / len(samples),
            'current_pau': sum(row[1] for row in samples) / len(samples),
            'capacitance': sum(row[2] for row in samples) / len(samples),
            'resistance': sum(row[3] for row in samples) / len(samples),
            'samples': len(samples)}


def _raw_row(config, voltage, point):
    if config['kind'] == 'IV':
        fields = [voltage, point['voltage_measured'], point['current_smu'], point.get('current_pau'), point['samples']]
    else:
        fields = [voltage, point['voltage_source'], point['capacitance'], point['resistance'], point['current_pau'], point['samples']]
    return '\t'.join('nan' if value is None else f'{value:.17g}' for value in fields) + '\n'


def run_measurement(config, stop_event, emit):
    """Acquire one directly connected pad without any relay/matrix operations."""
    if stop_event.is_set():
        return
    with _hardware_session():
        if stop_event.is_set():
            return
        schedule = acquisition_schedule(config)
        plan = [entry['voltage'] for entry in schedule]
        output = _prepare_output(config)
        emit('result_path', {'path': str(output)})
        name = f"{config['kind']}_SINGLE_{config['sensor_name']}_pad{config['pad_name']}.txt"
        header = '# Vinput(V)\tVsmu(V)\tIsmu(A)\tIpau(A)\tsamples\n' if config['kind'] == 'IV' else '# Vinput(V)\tVsource(V)\tC(F)\tR(Ohm)\tIpau(A)\tsamples\n'
        drivers = {}
        backend = None
        primary_error = None
        point_count = 0
        rate = None
        raw_meta = {
            'kind': config['kind'], 'measurement_system': 'single_pad',
            'selection_mode': 'single', 'sensor_name': config['sensor_name'],
            'pad_name': config['pad_name'], 'campaign': config['campaign'],
            'created_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'mode': 'hardware', 'simulation': False, 'status': 'starting',
            'point_count': 0, 'planned_points': len(plan),
            'stop_reason': None, 'error': None, 'config': dict(config),
            'voltage_provenance': 'SMU source readback' if config['kind'] == 'IV' else '6487 VSO voltage-source data; independent terminal-voltage readback unavailable',
        }
        metadata_path = output / 'meta.json'
        try:
            metadata_path.write_text(json.dumps(raw_meta, indent=2) + '\n', encoding='utf-8')
            with (output / name).open('x', encoding='utf-8') as raw_file:
                raw_file.write(header)
                raw_file.flush()
                backend_module = importlib.import_module('lgad_ivcv.inst.backend')
                backend = backend_module.InstrumentBackend()
                from .transport import install_backend_transport
                install_backend_transport(backend, emit)
                if config['kind'] == 'CV':
                    emit('log', {'message': f'LCR setup readback recovery policy: {LCR_SETUP_RECOVERY_POLICY}; QC CpRp/speed readbacks share bounded, verified-identity recovery.'})
                _open_and_configure(config, drivers, backend, stop_event, emit=emit)
                emit('devices', {name: {'resource': config[name + '_resource'], 'identity': getattr(driver, 'found_idn', ''), 'status': 'connected'} for name, driver in drivers.items()})
                timing = ("QC per-segment post-command settling and 5 V/s command-dispatch cap" if rate is not None or config.get('sweep_profile') == 'qc' else f"settling {config['settle_time']:g} s")
                emit('log', {'message': f"Single-pad direct acquisition: {config['iterations']} sample(s)/point, NPLC {config['integration_nplc']:g}, {timing}, startup {config['startup_delay']:g} s. No switching matrix is used."})
                if stop_event.is_set():
                    return
                source = drivers['smu'] if config['kind'] == 'IV' else drivers['pau']
                source.set_voltage(0)
                if config.get('sweep_profile') == 'qc':
                    rate = RateController(stop_event)
                source.set_output('ON')
                if stop_event.wait(config['startup_delay']):
                    return
                emit('target_started', {'target': 0, 'index': 0, 'total': 1})
                complete = True
                for entry in schedule:
                    voltage = entry['voltage']
                    if stop_event.is_set():
                        complete = False
                        break
                    if rate is not None:
                        dispatched = rate.command(voltage, source.set_voltage)
                    else:
                        dispatched = time.monotonic()
                        source.set_voltage(voltage)
                    if stop_event.wait(entry['settle_time']):
                        complete = False
                        break
                    read_started = time.monotonic()
                    point = _read_iv(config, drivers, stop_event) if config['kind'] == 'IV' else _read_cv(config, drivers, stop_event)
                    read_completed = time.monotonic()
                    if point is None:
                        complete = False
                        break
                    point.update(entry, voltage_commanded_at=dispatched,
                                 read_started_at=read_started, read_completed_at=read_completed,
                                 elapsed_since_command=read_completed-dispatched,
                                 timing_clock='monotonic_seconds')
                    raw_file.write(_raw_row(config, voltage, point))
                    raw_file.flush()
                    point_count += 1
                    emit('point', dict(point, voltage=voltage, target=0))
                    if config['kind'] == 'IV':
                        measured_voltage = point['voltage_measured']
                        if abs(measured_voltage - voltage) > max(.5, abs(voltage) * .02):
                            raise RuntimeError(f'SMU voltage tracking failure: set={voltage:.3f} V, measured={measured_voltage:.3f} V. The final reading was saved.')
                        if config['stop_on_compliance'] and abs(point['current_smu']) >= .95 * config['current_compliance']:
                            raise ComplianceStop(f"SMU current reached 95% of the configured {config['current_compliance']:g} A limit at {voltage:g} V. The threshold reading was saved.")
                if complete and not stop_event.is_set():
                    emit('target_completed', {'target': 0, 'index': 0, 'total': 1})
        except (SweepStopped, AcquisitionStopped) as exc:
            if not stop_event.is_set():
                primary_error = exc
                raise
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            errors = _shutdown(config, drivers, rate)
            errors.extend(_close_all(drivers, backend))
            failure = None
            if errors:
                message = 'Instrument output shutdown or close failed: ' + '; '.join(errors)
                if primary_error is not None:
                    message += f' (acquisition: {primary_error})'
                failure = RuntimeError(message)
            stopped_by_limit = isinstance(primary_error, ComplianceStop)
            error = failure if stopped_by_limit else failure or primary_error
            status = 'stopped' if not stopped_by_limit and stop_event.is_set() else 'completed'
            raw_meta.update(
                status='failed' if error is not None else status,
                point_count=point_count,
                ended_at=datetime.now().astimezone().isoformat(timespec='seconds'),
                stop_reason=str(primary_error) if stopped_by_limit else 'Stop requested by the user.' if stop_event.is_set() else None,
                error=str(error) if error is not None else None,
                shutdown_errors=errors,
            )
            try:
                temporary = metadata_path.with_suffix('.json.tmp')
                temporary.write_text(json.dumps(raw_meta, indent=2) + '\n', encoding='utf-8')
                temporary.replace(metadata_path)
            except Exception as exc:
                message = f'Could not save raw result metadata: {exc}'
                if failure or primary_error:
                    message += f' (acquisition/shutdown: {failure or primary_error})'
                failure = RuntimeError(message)
            if failure:
                raise failure from primary_error
