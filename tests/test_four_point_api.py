"""HTTP API for the 4-point page, in simulation only."""

import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import quote

from lgad_web.engine import RunManager
from lgad_web.server import LocalServer


class FourPointApiTests(unittest.TestCase):
    analysis_only = False

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        static = root / "static"
        static.mkdir()
        (static / "four-point.html").write_text("<title>4-point</title>", encoding="utf-8")
        self.manager = RunManager(root / "runs", simulation_delay=0)
        options = {"analysis_only": True, "acquisition_url": "http://127.0.0.1:8768/"} if self.analysis_only else {}
        self.server = LocalServer(("127.0.0.1", 0), self.manager, static, **options)
        self.server.four_point.simulation_step_delay = 0
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        _, config = self.request("GET", "/api/config")
        self.token = config["csrf_token"]

    def tearDown(self):
        service = self.server.four_point
        if service._thread is not None:
            service._thread.join(5)
        self.manager.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.directory.cleanup()

    def request(self, method, path, payload=None, headers=None, *, raw=False):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        actual = dict(headers or {})
        body = None if payload is None else json.dumps(payload)
        if body is not None:
            actual.setdefault("Content-Type", "application/json")
            actual.setdefault("X-LGAD-Token", getattr(self, "token", ""))
        connection.request(method, path, body, actual)
        response = connection.getresponse()
        content = response.read()
        result = (response.status, content if raw else json.loads(content) if content else None)
        self.last_headers = dict(response.getheaders())
        connection.close()
        return result

    def test_page_status_measure_list_and_csv(self):
        for page in ("/four-point", "/four-point.html"):
            status, content = self.request("GET", page, raw=True)
            self.assertEqual((status, content), (200, b"<title>4-point</title>"))
        status, state = self.request("GET", "/api/four-point/status")
        self.assertEqual(status, 200)
        self.assertTrue(state["simulation_allowed"])
        self.assertFalse(state["hardware_allowed"])
        self.assertEqual(state["smu_resource"], "GPIB0::18::INSTR")
        self.assertTrue(state["result_directory"].endswith("four_point"))

        status, _ = self.request("POST", "/api/four-point/measure", {}, {"X-LGAD-Token": "wrong"})
        self.assertEqual(status, 403)
        status, response = self.request("POST", "/api/four-point/measure", {"mode": "hardware", "wiring_confirmed": True})
        self.assertEqual(status, 400)
        status, response = self.request("POST", "/api/four-point/measure", {"currents_a": [2e-6]})
        self.assertEqual(status, 400)

        status, response = self.request("POST", "/api/four-point/measure",
                                        {"sample_name": "NPLUS L395 W5", "currents_a": [1e-7], "cycles": 2})
        self.assertEqual(status, 202)
        run_id = response["run"]["id"]
        deadline = time.monotonic() + 5
        while True:
            _, live = self.request("GET", "/api/four-point/run")
            if not live["busy"] or time.monotonic() > deadline:
                break
            time.sleep(0.02)
        self.assertEqual(live["run"]["status"], "completed")
        self.assertEqual(len(live["run"]["steps"]), 6)

        status, listing = self.request("GET", "/api/four-point/runs")
        self.assertEqual([run["id"] for run in listing["runs"]], [run_id])
        status, record = self.request("GET", f"/api/four-point/runs/{quote(run_id)}")
        self.assertEqual((status, record["id"]), (200, run_id))
        status, csv_data = self.request("GET", f"/api/four-point/runs/{quote(run_id)}/csv", raw=True)
        self.assertEqual(status, 200)
        self.assertTrue(self.last_headers["Content-Type"].startswith("text/csv"))
        self.assertIn(f'filename="{run_id}.csv"', self.last_headers["Content-Disposition"])
        self.assertEqual(len(csv_data.decode("utf-8-sig").splitlines()), 1 + 6 * 5)
        status, summary = self.request("GET", "/api/four-point/runs.csv", raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"r_ohm", summary)
        self.assertEqual(self.request("GET", "/api/four-point/runs/missing")[0], 404)
        self.assertEqual(self.request("GET", "/api/four-point/nothing")[0], 404)
        status, stopped = self.request("POST", "/api/four-point/stop", {})
        self.assertEqual((status, stopped["busy"]), (200, False))

    def test_korean_sample_name_and_ascii_download_name(self):
        status, response = self.request("POST", "/api/four-point/measure",
                                        {"sample_name": "엔플러스 막대", "currents_a": [1e-7], "cycles": 1})
        self.assertEqual(status, 202)
        self.server.four_point._thread.join(5)
        run_id = response["run"]["id"]
        self.assertIn("엔플러스_막대", run_id)
        status, _ = self.request("GET", f"/api/four-point/runs/{quote(run_id)}/csv", raw=True)
        self.assertEqual(status, 200)
        self.last_headers["Content-Disposition"].encode("ascii")


class AnalysisOnlyFourPointTests(FourPointApiTests):
    analysis_only = True

    def test_page_status_measure_list_and_csv(self):
        status, _ = self.request("GET", "/four-point", raw=True)
        self.assertEqual(status, 302)
        self.assertEqual(self.last_headers["Location"], "http://127.0.0.1:8768/four-point")
        status, state = self.request("GET", "/api/four-point/status")
        self.assertEqual(status, 200)
        self.assertFalse(state["simulation_allowed"])
        self.assertFalse(state["hardware_enabled"])
        status, _ = self.request("POST", "/api/four-point/measure", {"currents_a": [1e-7]})
        self.assertEqual(status, 403)

    def test_korean_sample_name_and_ascii_download_name(self):
        pass


if __name__ == "__main__":
    unittest.main()
