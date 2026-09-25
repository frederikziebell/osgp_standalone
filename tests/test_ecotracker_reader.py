import json
import os
import sys
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from ecotracker_reader import EcoTrackerReader  # noqa: E402

SAMPLE_JSON = {
    "power": 1791, "powerAvg": 1788, "agePower": 4387,
    "powerPhase1": 88, "powerPhase2": 120, "powerPhase3": 1582,
    "energyCounterOut": 961283, "energyCounterIn": 5223683,
    "rssi": -77, "ssid": "homewifi",
}


class _FakeResponse:
    """Stands in for the object urllib.request.urlopen() returns, as a context manager."""

    def __init__(self, body_bytes):
        self._body = body_bytes

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _response_for(payload_dict):
    return _FakeResponse(json.dumps(payload_dict).encode("utf-8"))


class TestEcoTrackerReader(unittest.TestCase):
    def setUp(self):
        self.reader = EcoTrackerReader("ecotracker.example:80", poll_interval_seconds=10)

    def test_successful_poll_populates_snapshot(self):
        with patch("urllib.request.urlopen", return_value=_response_for(SAMPLE_JSON)):
            self.reader._poll_once()
        snap = self.reader.get_snapshot()
        self.assertTrue(snap["connected"])
        self.assertIsNotNone(snap["last_update"])
        self.assertEqual(snap["power_w"], 1791.0)
        self.assertEqual(snap["power_avg_w"], 1788.0)
        self.assertEqual(snap["power_phase1_w"], 88.0)
        self.assertEqual(snap["power_phase2_w"], 120.0)
        self.assertEqual(snap["power_phase3_w"], 1582.0)
        self.assertEqual(snap["energy_in_wh"], 5223683.0)
        self.assertEqual(snap["energy_out_wh"], 961283.0)
        self.assertEqual(snap["age_power_ms"], 4387.0)
        self.assertEqual(snap["rssi_dbm"], -77.0)
        self.assertEqual(snap["ssid"], "homewifi")

    def test_network_error_marks_disconnected_without_crashing(self):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("no route")):
            self.reader._poll_once()
        self.assertFalse(self.reader.get_snapshot()["connected"])

    def test_timeout_marks_disconnected_without_crashing(self):
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            self.reader._poll_once()
        self.assertFalse(self.reader.get_snapshot()["connected"])

    def test_malformed_json_marks_disconnected_without_crashing(self):
        with patch("urllib.request.urlopen", return_value=_FakeResponse(b"not json")):
            self.reader._poll_once()
        self.assertFalse(self.reader.get_snapshot()["connected"])

    def test_missing_required_field_marks_disconnected_without_crashing(self):
        broken = dict(SAMPLE_JSON)
        del broken["power"]
        with patch("urllib.request.urlopen", return_value=_response_for(broken)):
            self.reader._poll_once()
        self.assertFalse(self.reader.get_snapshot()["connected"])

    def test_missing_optional_fields_still_succeeds(self):
        minimal = dict(SAMPLE_JSON)
        del minimal["rssi"]
        del minimal["ssid"]
        del minimal["agePower"]
        with patch("urllib.request.urlopen", return_value=_response_for(minimal)):
            self.reader._poll_once()
        snap = self.reader.get_snapshot()
        self.assertTrue(snap["connected"])
        self.assertIsNone(snap["rssi_dbm"])
        self.assertIsNone(snap["ssid"])
        self.assertIsNone(snap["age_power_ms"])

    def test_failed_poll_keeps_last_good_readings_visible(self):
        with patch("urllib.request.urlopen", return_value=_response_for(SAMPLE_JSON)):
            self.reader._poll_once()
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("no route")):
            self.reader._poll_once()
        snap = self.reader.get_snapshot()
        self.assertFalse(snap["connected"])
        self.assertEqual(snap["power_w"], 1791.0)  # stale but not wiped out

    def test_request_stop_lets_connect_and_run_exit_promptly(self):
        reader = EcoTrackerReader("ecotracker.example:80", poll_interval_seconds=0.05)
        with patch("urllib.request.urlopen", return_value=_response_for(SAMPLE_JSON)):
            thread = threading.Thread(target=reader.connect_and_run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 2.0
            while reader.get_snapshot()["last_update"] is None and time.monotonic() < deadline:
                time.sleep(0.01)  # wait for at least one poll to have happened
            reader.request_stop()
            thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive(), "connect_and_run() did not exit after request_stop()")
        self.assertTrue(reader.get_snapshot()["connected"])


if __name__ == "__main__":
    unittest.main()
