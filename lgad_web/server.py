"""Loopback-only HTTP API and static UI. No external service is required."""
from __future__ import annotations

import argparse
import csv
import hmac
import json
import mimetypes
import secrets
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .config import DEFAULTS, normalize_config, resolve_result_directory, voltage_plan
from .engine import BusyError, RunManager


ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_PAGES = {
    "/": "index.html",
    "/analysis": "analysis.html",
    "/single-pad": "single-pad.html",
    "/resistance": "resistance.html",
    "/four-point": "four-point.html",
}
ACQUISITION_PAGES = ("/", "/single-pad", "/resistance", "/four-point", "/four-point.html")


def open_result_directory(value):
    directory = resolve_result_directory(value)
    if not directory.is_dir():
        raise ValueError("The result directory does not exist or is not a folder.")

    opener = shutil.which("gio")
    command = [opener, "open"] if opener else [shutil.which("xdg-open")]
    if not command[0]:
        raise RuntimeError("No desktop file manager launcher is available.")
    try:
        subprocess.run([*command, str(directory)], check=True, timeout=8,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("Could not open the result directory in the desktop file manager.") from error


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, manager, static_dir=None, *, analysis_root=None,
                 analysis_only=False, acquisition_url=None):
        self.manager = manager
        self.analysis_only = analysis_only
        self.acquisition_url = acquisition_url
        self.static_dir = Path(static_dir or ROOT / "static").resolve()
        self.csrf_token = secrets.token_urlsafe(32)
        self.analysis_root = analysis_root
        self._analysis = None
        self._analysis_lock = threading.Lock()
        self._four_point = None
        self._four_point_lock = threading.Lock()
        super().__init__(address, RequestHandler)

    @property
    def analysis(self):
        # Scientific dependencies are optional for the measurement workspace.
        with self._analysis_lock:
            if self._analysis is None:
                from .analysis import AnalysisService
                options = {} if self.analysis_root is None else {"legacy_root": self.analysis_root}
                self._analysis = AnalysisService(self.manager.data_dir, **options)
            return self._analysis

    @property
    def four_point(self):
        with self._four_point_lock:
            if self._four_point is None:
                from .four_point import FourPointService
                self._four_point = FourPointService(self.manager)
            return self._four_point


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "LGADLocal/1.0"
    sys_version = ""

    def log_message(self, format, *args):
        # Snapshot polling is intentionally quiet; measurement events are durable.
        pass

    def _headers(self, status, content_type, size=None, *, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if size is not None:
            self.send_header("Content-Length", str(size))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()

    def _json(self, data, status=200):
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(raw))
        self.wfile.write(raw)

    def _valid_host(self):
        try:
            parsed = urlsplit("http://" + self.headers.get("Host", ""))
            return (parsed.hostname in ("127.0.0.1", "localhost")
                    and parsed.port == self.server.server_port
                    and not parsed.username and not parsed.password
                    and not parsed.path and not parsed.query and not parsed.fragment)
        except ValueError:
            return False

    def _check_request(self, *, write=False):
        if not self._valid_host():
            self._json({"error": "Connect using the local server address."}, 403)
            return False
        origin = self.headers.get("Origin")
        if origin:
            try:
                parsed = urlsplit(origin)
                same_origin = parsed.scheme == "http" and parsed.netloc == self.headers.get("Host") and not parsed.path
            except ValueError:
                same_origin = False
            if not same_origin:
                self._json({"error": "Instrument control requests from other sites are not allowed."}, 403)
                return False
        if write:
            token = self.headers.get("X-LGAD-Token", "")
            if not hmac.compare_digest(token.encode("utf-8"), self.server.csrf_token.encode("ascii")):
                self._json({"error": "The server session has changed. Refresh this page."}, 403)
                return False
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                self._json({"error": "A JSON request is required."}, 415)
                return False
        return True

    def do_GET(self):
        if not self._check_request():
            return
        path = unquote(urlsplit(self.path).path)
        workspace = path.removesuffix("/") or "/"
        try:
            if self.server.analysis_only and self.server.acquisition_url and workspace in ACQUISITION_PAGES:
                destination = self.server.acquisition_url.rstrip("/") + workspace
                self.send_response(302)
                self.send_header("Location", destination)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/api/config":
                from .hardware import LCR_SETUP_RECOVERY_POLICY
                from .transport import TRANSPORT_RECOVERY_POLICY, LCR_COMMAND_TERMINATION_POLICY
                self._json({"defaults": DEFAULTS, "hardware_enabled": self.server.manager.hardware_enabled and not self.server.analysis_only, "engine_available": self.server.manager.engine_available, "csrf_token": self.server.csrf_token,
                            "analysis_version": 2, "analysis_only": self.server.analysis_only,
                            "acquisition_url": self.server.acquisition_url,
                            "cv_setup_recovery_policy": LCR_SETUP_RECOVERY_POLICY,
                            "transport_recovery_policy": TRANSPORT_RECOVERY_POLICY,
                            "lcr_command_termination_policy": LCR_COMMAND_TERMINATION_POLICY})
            elif path == "/api/state":
                self._json(self.server.manager.snapshot())
            elif path == "/api/resistance/status":
                from .resistance import LCR_RESOURCE
                status = self.server.manager.resistance_status()
                if self.server.analysis_only:
                    status.update(hardware_enabled=False, hardware_allowed=False,
                                  hardware_block_reason="Use the measurement workspace for acquisition.")
                status.update(simulation_allowed=not self.server.analysis_only, lcr_resource=LCR_RESOURCE)
                self._json(status)
            elif path == "/api/health":
                self._json({"ok": True, "application": "LGAD Measurement Studio"})
            elif path == "/api/analysis/sessions":
                self._json(self.server.analysis.list_sessions())
            elif path.startswith("/api/screening/"):
                run_id = path.removeprefix("/api/screening/")
                meta = json.loads(self.server.manager.result_file(run_id, "meta.json").read_text(encoding="utf-8"))
                query = parse_qs(urlsplit(self.path).query)
                from .screening import summarize_screening
                with self.server.manager.result_file(run_id).open(encoding="utf-8-sig", newline="") as stream:
                    result = summarize_screening(csv.DictReader(stream), meta["config"], run_id,
                                                 query.get("voltage", [None])[0])
                self._json(result)
            elif path.startswith("/api/results/"):
                segments = path.strip("/").split("/")
                if len(segments) != 4 or segments[3] not in ("download", "meta", "readings"):
                    raise FileNotFoundError()
                filename = {"download": "points.csv", "meta": "meta.json", "readings": "readings.csv"}[segments[3]]
                result = self.server.manager.result_file(segments[2], filename)
                with result.open("rb") as stream:
                    content_type = "text/csv; charset=utf-8" if filename.endswith("csv") else "application/json; charset=utf-8"
                    suffix = "_readings" if filename == "readings.csv" else ""
                    self._headers(200, content_type, result.stat().st_size, filename=f"LGAD_{segments[2]}{suffix}.csv" if filename.endswith("csv") else None)
                    shutil.copyfileobj(stream, self.wfile, 64 * 1024)
            elif path.startswith("/api/four-point/"):
                from .four_point import api_get
                body, filename = api_get(self.server.four_point, path, analysis_only=self.server.analysis_only)
                if filename is None:
                    self._json(body)
                else:
                    raw = body.encode("utf-8-sig")
                    self._headers(200, "text/csv; charset=utf-8", len(raw), filename=filename)
                    self.wfile.write(raw)
            elif path.startswith("/api/"):
                raise FileNotFoundError()
            else:
                relative = WORKSPACE_PAGES.get(workspace, path.lstrip("/"))
                target = (self.server.static_dir / relative).resolve()
                if not target.is_relative_to(self.server.static_dir) or not target.is_file():
                    raise FileNotFoundError()
                raw = target.read_bytes()
                content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                if target.suffix in (".html", ".css", ".js"):
                    content_type += "; charset=utf-8"
                self._headers(200, content_type, len(raw))
                self.wfile.write(raw)
        except (FileNotFoundError, ValueError):
            self._json({"error": "The requested page or result was not found."}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError as exc:
            self._json({"error": f"Unable to read the file: {exc}"}, 500)
        except ImportError:
            self._json({"error": "Analysis dependencies are unavailable. Install requirements-analysis.txt and restart the server."}, 503)

    def do_POST(self):
        if not self._check_request(write=True):
            return
        try:
            path = urlsplit(self.path).path
            if self.server.analysis_only and path not in (
                    "/api/analysis/analyze", "/api/analysis/import", "/api/analysis/export"):
                self._json({"error": "This server provides offline analysis only. Use the measurement workspace for acquisition."}, 403)
                return
            length = int(self.headers.get("Content-Length", "0"))
            maximum = 48 * 1024 * 1024 if path == "/api/analysis/import" else 65536
            if not 0 < length <= maximum:
                raise ValueError(f"The request body must contain 1 to {maximum:,} bytes.")
            self.connection.settimeout(10)
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("A JSON object is required.")
            manager = self.server.manager
            if path == "/api/analysis/analyze":
                self._json(self.server.analysis.analyze(payload))
                return
            elif path == "/api/analysis/import":
                self._json(self.server.analysis.import_files(payload), 201)
                return
            elif path == "/api/analysis/export":
                self._export_analysis(payload)
                return
            elif path == "/api/open-result-directory":
                open_result_directory(payload.get("result_path"))
                self._json({"ok": True})
                return
            elif path == "/api/resistance/measure":
                self._json(manager.measure_resistance(payload))
                return
            elif path == "/api/four-point/measure":
                self._json(self.server.four_point.start(payload), 202)
                return
            elif path == "/api/four-point/stop":
                self._json(self.server.four_point.stop())
                return
            elif path == "/api/plan":
                config = normalize_config(payload)
                points = voltage_plan(config)
                from .sweep import acquisition_schedule, QC_REFERENCE
                if config["measurement_system"] == "matrix" and config["kind"] == "CV":
                    from .cv_acquisition import cv_acquisition_plan
                    acquisition = cv_acquisition_plan(config)
                    sample_count = sum(step["samples"] for step in acquisition)
                    profiles = []
                    for step in acquisition:
                        if step["profile"] not in {item["profile"] for item in profiles}:
                            profiles.append({key: step[key] for key in ("profile", "lcr_speed", "settle_time", "samples")})
                else:
                    iterations = (1 if config["measurement_system"] == "matrix" and config["kind"] == "IV"
                                  and config.get("sweep_profile") != "qc" else config["iterations"])
                    sample_count, profiles = len(points) * iterations, []
                self._json({"config": config, "points": points, "point_count": len(points), "sample_count": sample_count, "profiles": profiles,
                            "schedule": acquisition_schedule(config), "sweep_profile": config.get("sweep_profile", "manual"),
                            "qc_reference": QC_REFERENCE if config.get("sweep_profile") == "qc" else None})
                return
            elif path == "/api/start":
                state = manager.start(payload)
            elif path == "/api/resume":
                if set(payload) != {"run_id"}:
                    raise ValueError("Resume requires only the source run_id; its acquisition settings are restored from the saved result.")
                state = manager.resume(payload["run_id"])
            elif path == "/api/stop":
                state = manager.stop()
            elif path == "/api/discover":
                state = manager.auxiliary("discover", payload)
            elif path == "/api/matrix":
                state = manager.auxiliary("matrix", payload)
            else:
                self._json({"error": "This API endpoint is not supported."}, 404)
                return
            self._json(state, 202)
        except BusyError as exc:
            self._json({"error": str(exc)}, 409)
        except (ValueError, TypeError, UnicodeError) as exc:
            self._json({"error": str(exc)}, 400)
        except ImportError:
            self._json({"error": "Analysis dependencies are unavailable. Install requirements-analysis.txt and restart the server."}, 503)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self._json({"error": str(exc) or "Unable to complete the operation."}, 500)

    def _export_analysis(self, payload):
        output_format = payload.get("format", "csv")
        if output_format not in ("csv", "png", "svg"):
            raise ValueError("Choose CSV, PNG, or SVG for export.")
        settings = {key: value for key, value in payload.items() if key not in ("format", "chart", "log_y")}
        result = self.server.analysis.analyze(settings)
        if output_format == "csv":
            raw = self.server.analysis.summary_csv(result).encode("utf-8-sig")
            content_type = "text/csv; charset=utf-8"
        else:
            from .analysis_export import render_chart
            if "selected_targets" not in payload:
                result["settings"]["selected_targets"] = [trace["label"] for trace in result["traces"]]
            raw = render_chart(result, output_format, chart=payload.get("chart", "iv"), log_y=payload.get("log_y", True))
            content_type = "image/png" if output_format == "png" else "image/svg+xml"
        self._headers(200, content_type, len(raw), filename=f"LGAD_analysis.{output_format}")
        self.wfile.write(raw)


def main(argv=None):
    parser = argparse.ArgumentParser(description="LGAD browser measurement workspace (local PC only)")
    parser.add_argument("--port", type=int, default=8768)
    parser.add_argument("--allow-hardware", action="store_true", help="enable physical instrument control through the existing lgad_ivcv engine")
    parser.add_argument("--analysis-only", action="store_true", help="serve offline result analysis while denying acquisition and instrument commands")
    parser.add_argument("--acquisition-url", default=None, help="measurement workspace URL used by a separate analysis server")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data" / "runs", help="directory for browser session CSV files and logs")
    parser.add_argument("--analysis-root", type=Path, default=None, help="read-only legacy TXT result directory (default: ~/LGAD_measurement/result)")
    options = parser.parse_args(argv)
    if options.analysis_only and options.allow_hardware:
        parser.error("--analysis-only cannot be combined with --allow-hardware")
    if options.acquisition_url:
        parsed = urlsplit(options.acquisition_url)
        if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost") or parsed.username or parsed.password or parsed.query or parsed.fragment:
            parser.error("--acquisition-url must be a local HTTP measurement workspace URL")
    manager = RunManager(options.data_dir, hardware_enabled=options.allow_hardware)
    server = LocalServer(("127.0.0.1", options.port), manager, analysis_root=options.analysis_root,
                         analysis_only=options.analysis_only, acquisition_url=options.acquisition_url)
    print(f"LGAD Measurement Studio: http://127.0.0.1:{server.server_port}", flush=True)
    print("Hardware control: " + ("unavailable; offline analysis only" if options.analysis_only else "enabled (blocked while the desktop GUI is running)" if options.allow_hardware else "disabled; simulation is available"), flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("Stopping acquisition and saving results...", flush=True)
    finally:
        if not manager.shutdown():
            print("Waiting for instrument shutdown. The process will remain active until the measurement thread exits.", flush=True)
        server.server_close()
    return 0
