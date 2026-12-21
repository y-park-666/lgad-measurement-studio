"""Durable CSV and JSON output for DC and biased AC resistance batches."""

import csv
from datetime import datetime
import io
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile, mkdtemp

from .config import resolve_result_directory


_METADATA_FIELDS = (
    "kind", "mode", "sample_name", "instrument", "started_at", "completed_at",
    "requested_samples", "drive_level_v", "frequency_hz", "ac_drive_v", "equivalent_circuit", "settle_s",
)
_CSV_FIELDS = _METADATA_FIELDS + (
    "run_status", "bias_requested_v", "bias_setpoint_v", "bias_measured_v",
    "reading_index", "resistance_ohm", "status", "instrument_response", "reading_timestamp",
)
_NUMERIC_RESPONSE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?,?")


def _spreadsheet_text(value):
    if isinstance(value, str) and (
        value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
    ):
        return "'" + value
    return value


def _csv_text(result):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, _CSV_FIELDS)
    writer.writeheader()
    metadata = {field: result.get(field) for field in _METADATA_FIELDS}
    metadata["kind"] = result.get("kind", "dc")
    metadata["sample_name"] = _spreadsheet_text(metadata["sample_name"])
    metadata["run_status"] = result.get("status")
    for group in result.get("groups", [result]):
        bias = {field: group.get(field) for field in ("bias_requested_v", "bias_setpoint_v", "bias_measured_v")}
        for reading in group.get("readings", []):
            raw = reading.get("raw")
            if isinstance(raw, str) and not _NUMERIC_RESPONSE.fullmatch(raw.strip()):
                raw = _spreadsheet_text(raw)
            writer.writerow({
                **metadata, **bias, "reading_index": reading.get("index"),
                "resistance_ohm": reading.get("resistance_ohm"), "status": reading.get("status"),
                "instrument_response": raw, "reading_timestamp": reading.get("timestamp"),
            })
    return stream.getvalue()


def _replace_text(destination, text, *, encoding="utf-8"):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", newline="", encoding=encoding, dir=destination.parent,
                                prefix=f".{destination.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class ResistanceOutput:
    """Own one autosave directory and update it as readings arrive."""

    def __init__(self, payload, default_directory):
        requested_path = payload.get("result_path", "")
        if isinstance(requested_path, str) and not requested_path.strip():
            self.destination = Path(default_directory).resolve()
        else:
            self.destination = resolve_result_directory(requested_path)
        self.directory = None

    @property
    def prepared(self):
        return self.directory is not None

    def prepare(self):
        """Check the result directory can be written before the instrument is acquired."""
        if self.directory is None:
            timestamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
            try:
                self.destination.mkdir(parents=True, exist_ok=True)
                directory = Path(mkdtemp(prefix=f"resistance-{timestamp}-", dir=self.destination))
                _replace_text(directory / "readings.csv", _csv_text({}), encoding="utf-8-sig")
            except OSError as error:
                raise ValueError(f"Could not write resistance results in {self.destination}: {error}") from error
            self.directory = directory
        return self.directory

    def save(self, result):
        directory = self.prepare()
        csv_path = directory / "readings.csv"
        json_path = directory / "resistance.json"
        saved = {
            **result,
            "result_path": str(directory),
            "result_csv_path": str(csv_path),
            "result_json_path": str(json_path),
        }
        # JSON is the canonical snapshot and retains the instrument response verbatim.
        _replace_text(json_path, json.dumps(saved, ensure_ascii=False, allow_nan=False, indent=2) + "\n")
        _replace_text(csv_path, _csv_text(saved), encoding="utf-8-sig")
        return saved
