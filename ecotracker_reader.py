"""Polls an EcoTracker's own local HTTP API for live power readings, in place of talking
to the OSGP meter directly over a serial optical probe - EcoTracker firmware gained
native support for reading certain OSGP meters itself, which removes the need for a
Raspberry Pi wired to the meter's IR port at all. This only needs network access to the
EcoTracker, so it can run as a small service on any always-on Linux box on the same LAN.

Mirrors OsgpMeterReader's public shape (get_snapshot()/connect_and_run()/request_stop())
so history.py and dashboard.py work against either reader unchanged - deliberately not a
shared base class, since the two have nothing else in common (one speaks C12.18 framing
over a serial port with a multi-step login handshake; this one is a plain stateless HTTP
GET).

Sample response from http://<ecotracker-ip>/v1/json:
    {
      "power": 1791, "powerAvg": 1788, "agePower": 4387,
      "powerPhase1": 88, "powerPhase2": 120, "powerPhase3": 1582,
      "energyCounterOut": 961283, "energyCounterIn": 5223683,
      "rssi": -77, "ssid": "homewifi"
    }

"agePower" is milliseconds since the EcoTracker's own last reading from the meter - a
separate freshness signal from our own poll succeeding, since the EcoTracker can still
answer HTTP requests with stale cached data if it loses contact with the meter itself.
"rssi"/"ssid" describe the EcoTracker's own WiFi link, unrelated to whatever machine this
service runs on (see sysinfo.py for that).
"""

import json
import logging
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone

logger = logging.getLogger("EcoTrackerReader")

DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_POLL_INTERVAL_SECONDS = 10

# Fields required for a reading to count as valid - missing any of these means something
# is wrong with the EcoTracker's response, not just an absent optional extra.
_REQUIRED_KEYS = ("power", "powerAvg", "powerPhase1", "powerPhase2", "powerPhase3",
                  "energyCounterIn", "energyCounterOut")


def _optional_float(data, key):
    value = data.get(key)
    return float(value) if value is not None else None


class EcoTrackerReader:

    def __init__(self, host, poll_interval_seconds=DEFAULT_POLL_INTERVAL_SECONDS,
                 timeout_seconds=DEFAULT_TIMEOUT_SECONDS):
        self.host = host
        self.poll_interval_seconds = (poll_interval_seconds if poll_interval_seconds > 0
                                      else DEFAULT_POLL_INTERVAL_SECONDS)
        self.timeout_seconds = timeout_seconds
        self._url = "http://%s/v1/json" % host

        self._stop_requested = threading.Event()

        # Latest live readings, exposed to the dashboard web server. Guarded by a lock
        # since it's written from the poll loop thread and read from HTTP handler threads.
        self._state_lock = threading.Lock()
        self._state = {"connected": False, "last_update": None}

    def request_stop(self):
        """Requests a graceful shutdown; takes effect within one poll cycle."""
        self._stop_requested.set()

    def get_snapshot(self):
        """Returns a copy of the latest live readings, for the dashboard web server."""
        with self._state_lock:
            return dict(self._state)

    def connect_and_run(self):
        logger.info("Polling EcoTracker at %s every %ds", self._url, self.poll_interval_seconds)
        while not self._stop_requested.is_set():
            self._poll_once()
            self._stop_requested.wait(self.poll_interval_seconds)

    def _poll_once(self):
        try:
            request = urllib.request.Request(self._url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                body = response.read()
            data = json.loads(body)
        except (urllib.error.URLError, OSError) as e:
            logger.warning("Failed to reach EcoTracker at %s: %s", self._url, e)
            self._mark_disconnected()
            return
        except ValueError as e:
            logger.warning("EcoTracker at %s returned unparseable JSON: %s", self._url, e)
            self._mark_disconnected()
            return

        if not isinstance(data, dict) or any(key not in data for key in _REQUIRED_KEYS):
            logger.warning("EcoTracker response missing expected fields: %r", data)
            self._mark_disconnected()
            return

        try:
            reading = self._parse(data)
        except (TypeError, ValueError) as e:
            logger.warning("EcoTracker response had unexpected field types: %s", e)
            self._mark_disconnected()
            return

        logger.debug("EcoTracker: power=%sW phases=%s/%s/%sW in=%sWh out=%sWh",
                     reading["power_w"], reading["power_phase1_w"], reading["power_phase2_w"],
                     reading["power_phase3_w"], reading["energy_in_wh"], reading["energy_out_wh"])
        with self._state_lock:
            self._state.update(reading)
            self._state["connected"] = True
            # Timezone-aware (explicit UTC offset) so the dashboard's JS - which parses an
            # offset-less date-time string as *browser-local* time, not the reader's - can't
            # misread this as being off by whatever the two clocks' zones differ by.
            self._state["last_update"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _mark_disconnected(self):
        # Leaves the last good readings in place (only flips 'connected') - the dashboard's
        # own staleness check (based on how old 'last_update' is) is what actually tells the
        # user readings have gone stale, rather than everything blanking out on one failed poll.
        with self._state_lock:
            self._state["connected"] = False

    @staticmethod
    def _parse(data):
        return {
            "power_w": float(data["power"]),
            "power_avg_w": float(data["powerAvg"]),
            "power_phase1_w": float(data["powerPhase1"]),
            "power_phase2_w": float(data["powerPhase2"]),
            "power_phase3_w": float(data["powerPhase3"]),
            "energy_in_wh": float(data["energyCounterIn"]),
            "energy_out_wh": float(data["energyCounterOut"]),
            "age_power_ms": _optional_float(data, "agePower"),
            "rssi_dbm": _optional_float(data, "rssi"),
            "ssid": data.get("ssid"),
        }
