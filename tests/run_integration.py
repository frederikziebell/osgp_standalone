"""Runs main.py end-to-end against a real local HTTP server standing in for an
EcoTracker, then sends SIGINT to check the graceful shutdown path, and confirms the
dashboard actually served data that came from the fake EcoTracker (not just that
nothing crashed). Run directly: python3 tests/run_integration.py"""

import http.server
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

READING = {
    "power": 1791, "powerAvg": 1788, "agePower": 4387,
    "powerPhase1": 88, "powerPhase2": 120, "powerPhase3": 1582,
    "energyCounterOut": 961283, "energyCounterIn": 5223683,
    "rssi": -77, "ssid": "homewifi",
}


class _FakeEcoTrackerHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/v1/json":
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(READING).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # keep test output focused on main.py's own logging


fake_server = http.server.HTTPServer(("127.0.0.1", 0), _FakeEcoTrackerHandler)
fake_server_thread = threading.Thread(target=fake_server.serve_forever, daemon=True)
fake_server_thread.start()
fake_host = "127.0.0.1:%d" % fake_server.server_port

# Everything the run writes goes into a throwaway directory - in particular the history
# database, which would otherwise default to history.sqlite3 in the working directory and
# mix fake readings into a real one sitting there.
WORK_DIR = tempfile.mkdtemp(prefix="integration-")
CONFIG = os.path.join(WORK_DIR, "integration.properties")
HISTORY_DB = os.path.join(WORK_DIR, "history.sqlite3")
with open(CONFIG, "w") as f:
    f.write("ecotrackerHost=%s\npollIntervalSeconds=1\nlogLevel=DEBUG\n"
            "webPort=18080\nhistorySampleSeconds=1\nhistoryDbPath=%s\n"
            % (fake_host, HISTORY_DB))

sys.argv = ["main.py", CONFIG]
import main as main_mod

# Filled in by the background thread below, asserted on only *after* main_mod.main()
# has returned - an assert failing inside a background thread would just be printed
# and swallowed, leaving the SIGINT never sent and the main thread hanging forever.
captured = {}


def query_dashboard_then_interrupt():
    try:
        time.sleep(3)  # give main.py a couple of poll cycles against the fake server
        with urllib.request.urlopen("http://127.0.0.1:18080/api/live", timeout=2) as resp:
            captured["live"] = json.loads(resp.read())
        with urllib.request.urlopen("http://127.0.0.1:18080/api/history?range=24h", timeout=2) as resp:
            captured["history"] = json.loads(resp.read())
        with urllib.request.urlopen("http://127.0.0.1:18080/api/history?range=24h&mode=bars", timeout=2) as resp:
            captured["bars"] = json.loads(resp.read())
        today = time.strftime("%Y-%m-%d")
        with urllib.request.urlopen("http://127.0.0.1:18080/api/meter-reading?date=" + today, timeout=2) as resp:
            captured["meter"] = json.loads(resp.read())
    except Exception as e:
        captured["error"] = repr(e)
    finally:
        os.kill(os.getpid(), signal.SIGINT)


threading.Thread(target=query_dashboard_then_interrupt, daemon=True).start()
main_mod.main()

fake_server.shutdown()
history_db_written = os.path.exists(HISTORY_DB)
shutil.rmtree(WORK_DIR)

assert "error" not in captured, "failed to query the dashboard during the run: %s" % captured.get("error")
live = captured.get("live")
assert live is not None, "never got a response from /api/live"
assert live["connected"] is True, "reader never reported a successful poll"
assert live["power_w"] == 1791.0, "dashboard did not reflect the fake EcoTracker's reading"
assert live["power_phase1_w"] == 88.0, "per-phase power missing from the live snapshot"
assert live["energy_in_wh"] == 5223683.0, "cumulative energy missing from the live snapshot"
history = captured.get("history")
assert history is not None and len(history["points"]) >= 1, "no history was logged during the run"
bars = captured.get("bars")
assert bars is not None and len(bars["bars"]) == 24, "bar-chart history missing"
assert bars["bars"][-1]["power_w"] == 1791.0, "current hour's bar doesn't reflect the logged readings"
meter = captured.get("meter")
assert meter is not None and meter["reading"]["value"] == 5223683.0, "meter reading lookup failed"
assert history_db_written, "history was not logged to the configured historyDbPath"

print("\nIntegration run OK")
