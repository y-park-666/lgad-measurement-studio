"""Offline HTTP integration: source discovery through downloadable scientific plots."""
import http.client
import json
import math
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from lgad_web.engine import RunManager
from lgad_web.server import LocalServer


class AnalysisApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.legacy = self.root / "legacy"
        self.run = self.legacy / "2026-11-12" / "TEST_SENSOR" / "IV_PIXEL_2026-11-12T100000"
        self.run.mkdir(parents=True)
        rows = ["# Vinput(V) Vsmu(V) Ismu(A) Ipau(A)"]
        rows.extend(f"{-v} {-v*.98} {-1e-9*(1+v*v)} {-2e-10*(1+v*v)}" for v in range(0, 211, 10))
        (self.run / "IV_PIXEL_TEST_SENSOR_A00.txt").write_text("\n".join(rows))
        self.manager = RunManager(self.root / "runs", simulation_delay=0)
        self.server = LocalServer(("127.0.0.1", 0), self.manager, analysis_root=self.legacy)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.token = self.request("GET", "/api/config")[1]["csrf_token"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.manager.shutdown()
        self.thread.join(2)
        self.directory.cleanup()

    def request(self, method, path, payload=None, *, raw=False, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        body = None if payload is None else json.dumps(payload)
        headers = {} if body is None else {"Content-Type": "application/json", "X-LGAD-Token": self.token if token is None else token}
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        status, response_headers, content = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return status, content if raw else json.loads(content), response_headers

    def session_id(self):
        status, result, _ = self.request("GET", "/api/analysis/sessions")
        self.assertEqual(status, 200)
        return result["sessions"][0]["id"]

    def test_offline_analysis_and_exports_never_call_acquisition(self):
        session_id = self.session_id()
        payload = {"session_id": session_id, "reference_voltage": 100, "threshold_current": 1e-6}
        with patch.object(self.manager, "hardware_enabled", True), patch.object(self.manager, "start", side_effect=AssertionError("Acquisition called")), patch.object(self.manager, "auxiliary", side_effect=AssertionError("Hardware called")):
            status, result, _ = self.request("POST", "/api/analysis/analyze", payload)
            self.assertEqual(status, 200, result)
            self.assertEqual(len(result["traces"]), 1)
            self.assertIsNotNone(result["traces"][0]["metrics"]["current_at_reference"])
            self.assertEqual(result["map"]["mode"], "pixel")
            for extension, signature, mime in (("csv", b"sensor", "text/csv"), ("svg", b"<svg", "image/svg+xml"), ("png", b"\x89PNG", "image/png")):
                status, content, headers = self.request("POST", "/api/analysis/export", {**payload, "format": extension, "chart": "iv", "log_y": True}, raw=True)
                self.assertEqual(status, 200, content[:200])
                self.assertIn(signature, content)
                self.assertIn(mime, headers["Content-Type"])
                self.assertIn(f"LGAD_analysis.{extension}", headers["Content-Disposition"])
            for chart in ("k", "tracking"):
                status, content, _ = self.request("POST", "/api/analysis/export", {**payload, "format": "svg", "chart": chart, "log_y": False}, raw=True)
                self.assertEqual(status, 200, content[:200])
                self.assertIn(b"<svg", content)
            status, _, _ = self.request("POST", "/api/analysis/export", {**payload, "format": "svg", "selected_targets": []})
            self.assertEqual(status, 400)
        self.assertFalse(self.manager.snapshot()["busy"])

    def test_import_and_invalid_requests(self):
        file_payload = {"files": [{"name": "IV_PIXEL_import_B03.txt", "content": "# Vinput(V) Vsmu(V) Ismu(A) Ipau(A)\n0 0 1e-9 2e-9\n-10 -9.9 2e-9 3e-9"}]}
        status, imported, _ = self.request("POST", "/api/analysis/import", file_payload)
        self.assertEqual(status, 201, imported)
        status, result, _ = self.request("POST", "/api/analysis/analyze", {"session_id": imported["session_id"]})
        self.assertEqual(status, 200, result)
        self.assertEqual(len(result["traces"]), 1)
        status, _, _ = self.request("POST", "/api/analysis/import", file_payload, token="invalid")
        self.assertEqual(status, 403)
        for payload in ({"session_id": "../../etc/passwd"}, {"session_id": self.session_id(), "reference_voltage": "nan"}):
            status, _, _ = self.request("POST", "/api/analysis/analyze", payload)
            self.assertEqual(status, 400)
        status, _, _ = self.request("POST", "/api/analysis/export", {"session_id": self.session_id(), "format": "pdf"})
        self.assertEqual(status, 400)

    def test_analysis_page_resolves_without_exposing_source(self):
        for path in ("/analysis", "/analysis/"):
            status, content, _ = self.request("GET", path, raw=True)
            self.assertEqual(status, 200)
            self.assertIn(b"analysis.js", content)
        status, _, _ = self.request("GET", "/api/analysis/../../server.py")
        self.assertEqual(status, 404)

    def test_analysis_only_server_denies_every_measurement_mutation(self):
        self.server.analysis_only = True
        self.server.acquisition_url = "http://127.0.0.1:8768/"
        with patch.object(self.manager, "hardware_enabled", True), patch.object(self.manager, "start", side_effect=AssertionError("Acquisition called")), patch.object(self.manager, "auxiliary", side_effect=AssertionError("Hardware called")):
            for endpoint in ("start", "stop", "resume", "discover", "reset", "open-result-directory"):
                status, result, _ = self.request("POST", "/api/" + endpoint, {"run_id": "not-used"})
                self.assertEqual(status, 403, (endpoint, result))
            status, config, _ = self.request("GET", "/api/config")
            self.assertEqual(status, 200)
            self.assertEqual(config["analysis_version"], 2)
            self.assertTrue(config["analysis_only"])
            self.assertFalse(config["hardware_enabled"])
            status, result, _ = self.request("POST", "/api/analysis/analyze", {"session_id": self.session_id()})
            self.assertEqual(status, 200, result)
            for path, destination in (("/", "http://127.0.0.1:8768/"), ("/single-pad", "http://127.0.0.1:8768/single-pad")):
                status, _, headers = self.request("GET", path, raw=True)
                self.assertEqual(status, 302)
                self.assertEqual(headers["Location"], destination)

    def test_cv_capacitance_and_inverse_squared_exports(self):
        imported = self.request("POST", "/api/analysis/import", {"files": [{"name": "CV_TEST_A00.txt", "content": "# Vpau(V) C(F) R(Ohm) Ipau(A)\n0 1e-11 1e8 1e-9\n-10 8e-12 1e8 2e-9\n-20 6e-12 1e8 3e-9"}]})[1]
        for chart in ("cv", "inverse_c2"):
            status, content, _ = self.request("POST", "/api/analysis/export", {"session_id": imported["session_id"], "chart": chart, "format": "svg", "log_y": False}, raw=True)
            self.assertEqual(status, 200, content[:200])
            self.assertIn(b"<svg", content)

    def test_group_cv_vgl_analysis_and_scoped_exports_are_offline(self):
        rows = ["kind,selection_mode,target,voltage,capacitance,resistance,simulation"]
        for mode, knee in (("row", 49.), ("column", 49.2)):
            for index in range(301):
                bias = index * .2
                inv = (1e-6 + 1e-8 * bias if bias <= knee else
                       1e-6 + 1e-8 * knee + 8e-5 * min(bias - knee, 2) + 1e-8 * max(bias - knee - 2, 0))
                rows.append(f"CV,{mode},0,{-bias},{1e-12/math.sqrt(inv)},1e8,false")
        imported = self.request("POST", "/api/analysis/import", {"files": [{"name": "CV_groups.csv", "content": "\n".join(rows)}]})[1]
        payload = {"session_id": imported["session_id"], "analysis_kind": "CV", "reference_voltage": 50}
        with patch.object(self.manager, "start", side_effect=AssertionError("Acquisition called")), patch.object(self.manager, "auxiliary", side_effect=AssertionError("Hardware called")):
            status, result, _ = self.request("POST", "/api/analysis/analyze", payload)
            self.assertEqual(status, 200, result)
            self.assertEqual(len(result["cv_analysis"]["rows"]), 1)
            self.assertEqual(len(result["cv_analysis"]["columns"]), 1)
            self.assertAlmostEqual(result["cv_analysis"]["rows"][0]["vgl"], 49, places=3)
            self.assertFalse(result["cv_analysis"]["projection"]["measured"])
            self.assertEqual(len(result["cv_analysis"]["projection"]["values"]), 1)
            status, csv_data, _ = self.request("POST", "/api/analysis/export", {**payload, "format": "csv"}, raw=True)
            self.assertEqual(status, 200)
            self.assertIn(b"vgl_V", csv_data)
            self.assertIn(b"cv_fit_flags", csv_data)
            for chart in ("cv_dual", "vgl_profiles", "vgl_distribution", "vgl_projection"):
                status, svg, _ = self.request("POST", "/api/analysis/export", {**payload, "format": "svg", "chart": chart, "log_y": False}, raw=True)
                self.assertEqual(status, 200, (chart, svg[:300]))
                self.assertIn(b"<svg", svg)
            status, empty, _ = self.request("POST", "/api/analysis/analyze", {**payload, "analysis_kind": "IV"})
            self.assertEqual(status, 200, empty)
            self.assertEqual(empty["traces"], [])


if __name__ == "__main__":
    unittest.main()
