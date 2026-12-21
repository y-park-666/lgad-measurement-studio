"""Keithley 2470 4-point measurement tests with a fake instrument; no hardware is opened."""

from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lgad_web import four_point as fp
from lgad_web.engine import BusyError, RunManager


READ = ':READ? "defbuffer1", READ, SOUR'


class Fake2470:
    """Minimal 2470 state machine that rejects the unsafe orderings this page must avoid."""

    def __init__(self, *, resistance=12_730.0, offset=0.94e-3, terminals="REAR", unit="OHM", output="0",
                 ignore=(), fail_read_after=None, stuck_output=False, error_after=None, prior_errors=()):
        self.state = {"output": output, "terminals": terminals, "unit": unit, "volt_rsen": "0", "curr_rsen": "0",
                      "source_function": "VOLT", "sense_function": '"CURR:DC"', "current": 0.0, "vlim": 21.0,
                      "nplc": 1.0}
        self.resistance = resistance
        self.offset = offset
        self.ignore = set(ignore)
        self.fail_read_after = fail_read_after
        self.stuck_output = stuck_output
        self.error_after = error_after or {}
        self.errors = list(prior_errors)
        self.writes = []
        self.queries = []
        self.reads = 0
        self.commands = []
        self.address = 18
        self.controller = SimpleNamespace(command=lambda data: self.commands.append(bytes(data)))

    def write(self, command):
        self.writes.append(command)
        head, _, argument = command.partition(" ")
        state = self.state
        if head in self.ignore:
            return
        if head in (":ROUT:TERM", ":SENS:VOLT:RSEN", ":SENS:CURR:RSEN") and state["output"] == "1":
            raise AssertionError(f"{command} while the output is ON")
        if head == ":OUTP":
            if argument == "ON":
                if state["unit"] != "VOLT" or state["terminals"] != "FRON":
                    raise AssertionError("Output enabled before VOLT unit and FRONT terminals were verified.")
                state["output"] = "1"
            elif not self.stuck_output:
                state["output"] = "0"
        elif head == ":ROUT:TERM":
            state["terminals"] = argument[:4]
        elif head == ":SENS:VOLT:UNIT":
            state["unit"] = argument
        elif head in (":SENS:VOLT:RSEN", ":SENS:CURR:RSEN"):
            state["volt_rsen" if "VOLT" in head else "curr_rsen"] = "1" if argument == "ON" else "0"
        elif head == ":SOUR:FUNC":
            state["source_function"] = argument
        elif head == ":SENS:FUNC":
            state["sense_function"] = '"VOLT:DC"' if argument == '"VOLT"' else argument
        elif head == ":SOUR:CURR":
            state["current"] = float(argument)
        elif head == ":SOUR:CURR:VLIM":
            state["vlim"] = float(argument)
        elif head == ":SENS:VOLT:NPLC":
            state["nplc"] = float(argument)
        elif head == "*CLS":
            self.errors.clear()
        elif head not in (":SOUR:CURR:RANG:AUTO", ":SOUR:CURR:READ:BACK", ":SENS:VOLT:RANG:AUTO"):
            raise AssertionError(f"Unexpected write: {command}")

    def query(self, command):
        self.queries.append(command)
        state = self.state
        if command in self.error_after:
            self.errors.append(self.error_after[command])
        if command == READ:
            if state["output"] != "1":
                raise AssertionError("READ? with the output OFF")
            self.reads += 1
            if self.fail_read_after is not None and self.reads > self.fail_read_after:
                raise RuntimeError("GPIB0::18::INSTR query failed: timeout")
            current = state["current"] * (1 - 3e-5)
            voltage = self.offset + current * self.resistance
            if state["unit"] == "OHM":
                voltage = voltage / current if current else 9.9e37
            return f"{voltage:.9e},{current:.9e}"
        if command == ":SYST:ERR?":
            return self.errors.pop(0) if self.errors else '0,"No error"'
        return {
            "*IDN?": "KEITHLEY INSTRUMENTS,MODEL 2470,04530177,1.7.7b", "*LANG?": "SCPI",
            ":OUTP?": state["output"], ":ROUT:TERM?": state["terminals"],
            ":SOUR:FUNC?": state["source_function"], ":SENS:FUNC?": state["sense_function"],
            ":SENS:VOLT:UNIT?": state["unit"], ":SENS:VOLT:RSEN?": state["volt_rsen"],
            ":SENS:CURR:RSEN?": state["curr_rsen"], ":SOUR:CURR?": f"{state['current']:.6E}",
            ":SOUR:CURR:VLIM?": f"{state['vlim']:.6E}", ":SENS:VOLT:NPLC?": f"{state['nplc']:.6E}",
            ":SOUR:CURR:VLIM:TRIP?": "0",
        }[command]


class FakeBackend:
    def __init__(self, resource, failures=()):
        self.resource = resource
        self.failures = list(failures)
        self.closed = False

    def open_resource(self, name):
        if self.failures:
            raise self.failures.pop(0)
        return self.resource

    def close(self):
        self.closed = True


class InstantContext(fp._RunContext):
    def wait(self, seconds):
        return self.stop_event.is_set()


def settings(**overrides):
    payload = {"mode": "hardware", "wiring_confirmed": True, "currents_a": [100e-9, 1e-6], **overrides}
    return fp.normalize_request(payload, allow_hardware=True)


class ValidationTests(unittest.TestCase):
    def test_defaults_and_nanoamp_rounding(self):
        result = fp.normalize_request({"currents_a": [1000 * 1e-9, 100 * 1e-9], "sample_name": "  NPLUS W5 "})
        self.assertEqual(result["currents_a"], [1e-7, 1e-6])
        self.assertEqual(result["kind"], "four_wire")
        self.assertEqual(result["sample_name"], "NPLUS W5")
        self.assertEqual((result["v_limit_v"], result["cycles"], result["reads_per_step"], result["nplc"],
                          result["settle_s"]), (1.0, 3, 5, 1.0, 0.5))
        self.assertEqual(result["smu_resource"], "GPIB0::18::INSTR")
        self.assertEqual(len(fp.step_plan(result)), 2 + 2 * 3 * 2)
        self.assertEqual(fp.step_plan(result)[1:3], [(1e-7, "pair", 0), (-1e-7, "pair", 0)])

    def test_invalid_requests(self):
        for payload, allow in (
            ({"currents_a": [1.1e-6]}, False), ({"currents_a": [0]}, False), ({"currents_a": [-1e-7]}, False),
            ({"currents_a": [True]}, False), ({"currents_a": [1e-7, 1e-7]}, False), ({"currents_a": []}, False),
            ({"currents_a": [1e-9 * n for n in range(1, 7)]}, False), ({"currents_a": 1e-7}, False),
            ({"v_limit_v": 0.01}, False), ({"v_limit_v": 11}, False), ({"cycles": 3.0}, False),
            ({"reads_per_step": 0}, False), ({"nplc": 20}, False), ({"settle_s": 0}, False),
            ({"kind": "resistance"}, False), ({"smu_resource": "GPIB0::31::INSTR"}, False),
            ({"return_to_local": 1}, False), ({"mode": "hardware", "wiring_confirmed": True}, False),
            ({"mode": "hardware"}, True), ({"mode": "hardware", "wiring_confirmed": "yes"}, True),
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                fp.normalize_request(payload, allow_hardware=allow)


class AnalysisTests(unittest.TestCase):
    def step(self, set_a, voltage, current, phase="pair", cycle=0, tripped=False):
        return fp.make_step(set_a, phase, cycle if phase == "pair" else None, [(voltage, current)] * 3, tripped)

    def test_pair_resistance_uses_readback_current_and_complete_pairs(self):
        steps = [self.step(0, 1e-3, 0, "zero_start")]
        for cycle in range(2):
            steps += [self.step(1e-7, 1e-3 + 1e4 * 0.99e-7, 0.99e-7, cycle=cycle),
                      self.step(-1e-7, 1e-3 - 1e4 * 0.99e-7, -0.99e-7, cycle=cycle)]
        steps.append(self.step(1e-7, 5.0, 1e-7, cycle=2))  # stopped before its −I half
        results, zero = fp.summarize_steps(steps, [1e-7])
        self.assertEqual(zero, [1e-3])
        self.assertEqual(len(results[0]["r_pairs_ohm"]), 2)
        self.assertAlmostEqual(results[0]["r_ohm"], 1e4, places=6)
        self.assertAlmostEqual(results[0]["offset_v"], 1e-3)
        self.assertEqual(results[0]["spread"], 0)

    def test_overflow_readings_are_excluded(self):
        step = fp.make_step(1e-7, "pair", 0, [(9.9e37, 1e-7), (2e-3, 1e-7), (float("nan"), 1e-7)], False)
        self.assertEqual(step["v_mean"], 2e-3)
        self.assertEqual(step["invalid_readings"], 2)
        self.assertIsNone(step["readings"][2]["v"])
        json.dumps(step, allow_nan=False)

    def test_warning_codes(self):
        record = {"v_limit_v": 1.0, "zero_current_v": [-0.176, -0.170], "steps": [{"invalid_readings": 2}],
                  "results": [{"current_a": 1e-7, "r_ohm": 6899.0, "spread": 0.35, "v_plus": -0.1757,
                               "v_minus": -0.1771, "v_limit_tripped": False},
                              {"current_a": 1e-6, "r_ohm": 6390.0, "spread": 0.01, "v_plus": 0.95,
                               "v_minus": -0.2, "v_limit_tripped": True}]}
        codes = [warning["code"] for warning in fp.assess(record)]
        self.assertEqual(codes, ["spread_high", "v_limit_tripped", "zero_offset_large", "zero_drift",
                                 "current_dependence", "invalid_readings"])
        clean = {"v_limit_v": 1.0, "zero_current_v": [0.94e-3, 0.92e-3],
                 "results": [{"current_a": 1e-7, "r_ohm": 12727.0, "spread": 0.0019, "v_plus": 2.214e-3,
                              "v_minus": -0.331e-3, "v_limit_tripped": False}]}
        self.assertEqual(fp.assess(clean), [])


class HardwareSequenceTests(unittest.TestCase):
    def run_fake(self, smu, *, options=None, backend_failures=(), stop_after_steps=None, usb=None):
        record = fp.new_record(settings(**(options or {})))
        stop = threading.Event()
        saved = []

        def save(snapshot):
            saved.append(snapshot)
            if stop_after_steps is not None and len(snapshot["steps"]) >= stop_after_steps:
                stop.set()

        ctx = InstantContext(record, threading.RLock(), stop, save)
        backend = FakeBackend(smu, backend_failures)
        modules = {"lgad_ivcv.inst.backend": SimpleNamespace(InstrumentBackend=lambda: backend), **(usb or {})}
        with patch("lgad_web.four_point._hardware_session", return_value=nullcontext()), \
             patch("lgad_web.four_point.install_backend_transport"), \
             patch("lgad_web.four_point.time.sleep"), \
             patch("lgad_web.four_point.importlib.import_module", side_effect=lambda name: modules[name]):
            try:
                fp._acquire_hardware(ctx, settings(**(options or {})))
                error = None
            except (Exception, fp._Stopped) as caught:
                error = caught
        self.assertTrue(backend.closed)
        return record, error

    def test_four_wire_run_switches_front_and_restores_rear_two_wire(self):
        smu = Fake2470(terminals="REAR", unit="OHM")
        record, error = self.run_fake(smu)
        self.assertIsNone(error)
        self.assertEqual(record["instrument_before"]["terminals"], "REAR")
        self.assertEqual(record["instrument_before"]["volt_unit"], "OHM")
        self.assertEqual(smu.state["terminals"], "REAR")
        self.assertEqual((smu.state["volt_rsen"], smu.state["curr_rsen"], smu.state["output"]), ("0", "0", "0"))
        self.assertIs(record["settings_restored"], True)
        self.assertEqual(record["output_after"], "0")
        self.assertEqual(len(record["steps"]), 14)
        self.assertAlmostEqual(record["results"][0]["r_ohm"], 12_730.0, delta=0.01)
        self.assertAlmostEqual(record["results"][1]["r_ohm"], 12_730.0, delta=0.01)
        self.assertAlmostEqual(record["zero_current_v"][0], 0.94e-3)
        writes = smu.writes
        self.assertLess(writes.index(":ROUT:TERM FRON"), writes.index(":OUTP ON"))
        self.assertLess(writes.index(":SENS:VOLT:UNIT VOLT"), writes.index(":OUTP ON"))
        self.assertIn(":SENS:VOLT:RSEN ON", writes[:writes.index(":OUTP ON")])
        last_off = len(writes) - 1 - writes[::-1].index(":OUTP OFF")
        self.assertLess(last_off, writes.index(":ROUT:TERM REAR"))
        self.assertLess(writes.index(":SOUR:CURR 0", writes.index(":OUTP ON")), last_off)
        self.assertEqual(smu.commands, [bytes([0x3F, 0x20 + 18, 0x01])])
        self.assertEqual(record["front_panel_local"], "sent")

    def test_two_wire_comparison_uses_force_sensing(self):
        smu = Fake2470(terminals="FRON", unit="VOLT")
        record, error = self.run_fake(smu, options={"kind": "two_wire_force"})
        self.assertIsNone(error)
        self.assertIn(":SENS:VOLT:RSEN OFF", smu.writes[:smu.writes.index(":OUTP ON")])
        self.assertNotIn(":SENS:VOLT:RSEN ON", smu.writes)
        self.assertNotIn(":ROUT:TERM FRON", smu.writes)
        self.assertEqual(record["kind"], "two_wire_force")

    def test_output_already_on_is_never_touched(self):
        smu = Fake2470(output="1")
        record, error = self.run_fake(smu)
        self.assertIn("OUTPUT이 켜져", str(error))
        self.assertEqual(smu.writes, [])
        self.assertEqual(smu.state["output"], "1")

    def test_state_query_error_aborts_before_any_change(self):
        smu = Fake2470(error_after={":SENS:CURR:RSEN?": '-113,"Undefined header"'})
        record, error = self.run_fake(smu)
        self.assertIn("-113", str(error))
        self.assertEqual(smu.writes, [])

    def test_prior_error_queue_is_logged_not_fatal(self):
        smu = Fake2470(prior_errors=['-113,"Undefined header"'])
        record, error = self.run_fake(smu)
        self.assertIsNone(error)
        self.assertTrue(any("-113" in entry["message"] for entry in record["log"]))

    def test_unit_not_verified_never_enables_output_and_still_restores(self):
        smu = Fake2470(ignore={":SENS:VOLT:UNIT"})
        record, error = self.run_fake(smu)
        self.assertIn(":SENS:VOLT:UNIT?", str(error))
        self.assertNotIn(":OUTP ON", smu.writes)
        self.assertEqual(smu.state["terminals"], "REAR")
        self.assertIs(record["settings_restored"], True)

    def test_read_failure_turns_output_off_and_keeps_partial_steps(self):
        smu = Fake2470(fail_read_after=12)
        record, error = self.run_fake(smu)
        self.assertIn("timeout", str(error))
        self.assertEqual(len(record["steps"]), 2)
        self.assertEqual(smu.state["output"], "0")
        self.assertEqual(smu.state["terminals"], "REAR")
        self.assertIs(record["settings_restored"], True)

    def test_stop_skips_remaining_steps_and_shuts_down(self):
        smu = Fake2470()
        record, error = self.run_fake(smu, stop_after_steps=3)
        self.assertIsInstance(error, fp._Stopped)
        self.assertEqual(len(record["steps"]), 3)
        self.assertEqual((smu.state["output"], smu.state["terminals"], smu.state["volt_rsen"]), ("0", "REAR", "0"))

    def test_unverified_output_off_leaves_sense_and_terminals_untouched(self):
        smu = Fake2470(stuck_output=True)
        record, error = self.run_fake(smu)
        self.assertIn("OUTPUT OFF를 확인하지 못했습니다", str(error))
        self.assertIs(record["settings_restored"], False)
        self.assertEqual(record["output_after"], "1")
        after_on = smu.writes[smu.writes.index(":OUTP ON"):]
        self.assertNotIn(":ROUT:TERM REAR", after_on)
        self.assertNotIn(":SENS:VOLT:RSEN OFF", after_on)
        self.assertEqual(smu.commands, [bytes([0x3F, 0x32, 0x01])])

    def test_adapter_usb_timeout_resets_once_then_retries(self):
        device = SimpleNamespace(resets=0)
        device.reset = lambda: setattr(device, "resets", device.resets + 1)
        disposed = []
        usb = {"usb.core": SimpleNamespace(find=lambda **ids: device if ids == {"idVendor": 0x3923, "idProduct": 0x709B} else None),
               "usb.util": SimpleNamespace(dispose_resources=disposed.append)}
        smu = Fake2470()
        record, error = self.run_fake(smu, backend_failures=[OSError(110, "Operation timed out")], usb=usb)
        self.assertIsNone(error)
        self.assertEqual(device.resets, 1)
        self.assertEqual(disposed, [device])
        self.assertIs(record["adapter_usb_reset"], True)

        smu = Fake2470()
        record, error = self.run_fake(smu, options={"reset_adapter_on_timeout": False},
                                      backend_failures=[OSError(110, "Operation timed out")], usb=usb)
        self.assertIn("응답하지 않습니다", str(error))
        self.assertEqual(device.resets, 1)
        self.assertEqual(smu.writes, [])

    def test_return_to_local_can_be_skipped(self):
        smu = Fake2470()
        record, error = self.run_fake(smu, options={"return_to_local": False})
        self.assertIsNone(error)
        self.assertEqual(smu.commands, [])
        self.assertEqual(record["front_panel_local"], "skipped")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.manager = RunManager(root / "runs", simulation_delay=0)
        self.service = fp.FourPointService(self.manager, simulation_step_delay=0)

    def tearDown(self):
        self.manager.shutdown()
        self.directory.cleanup()

    def wait(self):
        self.service._thread.join(5)
        self.assertFalse(self.service.running())

    def test_simulation_run_is_saved_listed_and_exported(self):
        started = self.service.start({"sample_name": "W5 bar", "currents_a": [1e-7, 1e-6], "cycles": 2,
                                      "reads_per_step": 4})
        self.assertEqual(started["run"]["status"], "running")
        self.wait()
        self.assertEqual(self.service.directory, Path(self.directory.name).resolve() / "four_point")
        run = self.service.live()["run"]
        self.assertEqual(run["status"], "completed")
        self.assertTrue(run["id"].startswith("sim-fourpt-"))
        self.assertEqual(len(run["steps"]), 10)
        self.assertAlmostEqual(run["results"][0]["r_ohm"], 12_730.0, delta=150)
        self.assertFalse(self.manager.snapshot()["busy"])
        saved = json.loads((self.service.directory / f"{run['id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["results"], run["results"])
        listed = self.service.list_runs()
        self.assertEqual([item["id"] for item in listed], [run["id"]])
        self.assertEqual(listed[0]["mode"], "simulation")
        body, filename = fp.api_get(self.service, f"/api/four-point/runs/{run['id']}/csv")
        self.assertEqual(len(body.splitlines()), 1 + 10 * 4)
        self.assertTrue(filename.endswith(".csv"))
        summary, _ = fp.api_get(self.service, "/api/four-point/runs.csv")
        self.assertEqual(len(summary.splitlines()), 1 + 2)

    def test_legacy_script_files_load_without_recomputing(self):
        self.service.directory.mkdir(parents=True)
        legacy = {"kind": "four_wire", "sample_name": "NPLUS L395 W10", "started_at": "2026-12-16T16:16:15+09:00",
                  "v_limit_v": 1.0, "nplc": 1, "reads_per_step": 5, "cycles": 3, "output_after": "0",
                  "zero_current_v": [-0.176, -0.1763], "note": "Front-panel measure unit was OHM",
                  "results": [{"current_a": 1e-7, "r_ohm": 6898.99, "r_pairs_ohm": [8410.2, 6303.8, 5982.8],
                               "spread": 0.35, "v_plus": -0.1757, "v_minus": -0.1771, "v_limit_tripped": False}],
                  "steps": [{"set_a": 0.0, "readings": [{"v": 1.0e12, "i": 1e-13}], "v_limit_tripped": False,
                             "v_mean": 1.0e12, "i_mean": 1e-13}]}
        path = self.service.directory / "fourpt-20261216-161615-NPLUS_L395_W10.json"
        path.write_text(json.dumps(legacy), encoding="utf-8")
        before = path.read_bytes()
        (self.service.directory / ".partial.json").write_text("{", encoding="utf-8")
        (self.service.directory / "broken.json").write_text("{", encoding="utf-8")
        [item] = self.service.list_runs()
        self.assertTrue(item["legacy"])
        self.assertEqual((item["mode"], item["status"]), ("hardware", "completed"))
        self.assertEqual(item["results"][0]["r_ohm"], 6898.99)
        self.assertIn("zero_offset_large", item["warning_codes"])
        record = self.service.load_run(item["id"])
        self.assertEqual(record["results"], legacy["results"])
        self.assertEqual(record["currents_a"], [1e-7])
        self.assertEqual(path.read_bytes(), before)

    def test_run_ids_cannot_escape_the_folder(self):
        for run_id in ("../runs", "a/b", ".hidden", "", "x" * 201, "nope"):
            with self.subTest(run_id=run_id), self.assertRaises(FileNotFoundError):
                self.service.load_run(run_id)

    def test_hardware_run_holds_the_workspace_busy_flag(self):
        self.manager.hardware_enabled = True
        observed = {}

        def fake_acquire(ctx, run_settings):
            observed["busy"] = self.manager.snapshot()["busy"]
            observed["operation"] = self.manager._state["operation"]
            with self.assertRaises(BusyError):
                self.service.start({})
            with self.assertRaises(BusyError):
                self.manager._check_ready("hardware")

        with patch.object(RunManager, "engine_available", True), \
             patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.four_point._acquire_hardware", side_effect=fake_acquire):
            self.service.start({"mode": "hardware", "wiring_confirmed": True, "sample_name": "W10"})
            self.wait()
        self.assertEqual(observed, {"busy": True, "operation": "four_point"})
        self.assertFalse(self.manager.snapshot()["busy"])
        run = self.service.live()["run"]
        self.assertEqual(run["status"], "completed")
        self.assertTrue(run["id"].startswith("fourpt-"))

    def test_hardware_cleanup_failure_marks_the_run_failed(self):
        self.manager.hardware_enabled = True

        def fake_acquire(ctx, run_settings):
            ctx.set(cleanup_error="2470 OUTPUT OFF를 확인하지 못했습니다.")
            raise fp._Stopped()

        with patch.object(RunManager, "engine_available", True), \
             patch("lgad_web.hardware.hardware_block_reason", return_value=None), \
             patch("lgad_web.four_point._acquire_hardware", side_effect=fake_acquire):
            self.service.start({"mode": "hardware", "wiring_confirmed": True})
            self.wait()
        run = self.service.live()["run"]
        self.assertEqual(run["status"], "failed")
        self.assertIn("OUTPUT OFF", run["error"])
        self.assertFalse(self.manager.snapshot()["busy"])

    def test_hardware_requires_enabled_server(self):
        with self.assertRaises(ValueError):
            self.service.start({"mode": "hardware", "wiring_confirmed": True})
        self.assertFalse(self.manager.snapshot()["busy"])
        self.assertFalse(self.service.directory.exists())


if __name__ == "__main__":
    unittest.main()
