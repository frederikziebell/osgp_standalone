"""Host system health stats (CPU load, memory, temperature) for the dashboard's small
status readout - stdlib only, no psutil. Linux-only (reads /proc and /sys), which is
fine since the deployment target is Raspberry Pi OS; any field that can't be read
(missing file, running on a non-Linux dev machine, etc.) comes back as None rather
than raising, so the dashboard can just omit it.
"""

import glob
import os
import subprocess
import time


def _read_temp_c():
    # Thermal zone numbering varies across Pi models/kernel versions (the CPU isn't
    # always thermal_zone0), so scan for the first zone file that actually parses
    # rather than hardcoding one path.
    for path in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
        try:
            with open(path) as f:
                millidegrees = int(f.read().strip())
        except (OSError, ValueError):
            continue
        return millidegrees / 1000.0
    return None


def _read_memory_percent():
    try:
        fields = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, rest = line.partition(":")
                fields[key] = int(rest.strip().split()[0])  # kB
    except (OSError, ValueError):
        return None
    total = fields.get("MemTotal")
    available = fields.get("MemAvailable")
    if not total or available is None:
        return None
    return (total - available) / total * 100.0


def _read_load_average():
    try:
        return os.getloadavg()[0]
    except OSError:
        return None


def _read_default_route_iface():
    # /proc/net/route: header line, then one row per route, destination in hex ("00000000"
    # is the default route - "the rest of the internet", not a specific subnet). If more
    # than one default route exists (e.g. both an onboard and a USB WiFi adapter connected
    # at once), the kernel actually uses the one with the lowest metric, so prefer that one
    # rather than just the first row.
    try:
        with open("/proc/net/route") as f:
            lines = f.readlines()[1:]
    except OSError:
        return None
    best_iface, best_metric = None, None
    for line in lines:
        fields = line.split()
        if len(fields) < 7 or fields[1] != "00000000":
            continue
        try:
            metric = int(fields[6])
        except ValueError:
            metric = 0
        if best_metric is None or metric < best_metric:
            best_iface, best_metric = fields[0], metric
    return best_iface


def _read_wifi_signal_dbm():
    # /proc/net/wireless is stdlib-free and needs no extra permissions, unlike iwconfig/iw.
    # Format (fields after the interface name): status, link quality, signal level (dBm),
    # noise level, then packet-discard counters - each numeric field has a trailing "."
    # baked into the kernel's own formatting, not a decimal point.
    try:
        with open("/proc/net/wireless") as f:
            lines = f.readlines()[2:]  # first two lines are a fixed header
    except OSError:
        return None
    entries = {}
    for line in lines:
        iface, sep, data = line.partition(":")
        if not sep:
            continue
        fields = data.split()
        if len(fields) < 3:
            continue
        try:
            entries[iface.strip()] = float(fields[2].rstrip("."))
        except ValueError:
            continue

    # Prefer whichever interface is actually carrying traffic right now (the default
    # route), not just the first WiFi interface the kernel happens to list - with two
    # WiFi adapters (e.g. an onboard chip plus a USB one added for better reception),
    # the idle one could otherwise get reported forever. This also correctly shows no
    # WiFi reading at all when the active connection turns out to be wired, even if an
    # unused WiFi interface is still technically up.
    default_iface = _read_default_route_iface()
    if default_iface is not None:
        return entries.get(default_iface)

    # Couldn't tell which interface is active (e.g. /proc/net/route unreadable) - best
    # effort, same as before: any interface that looks like WiFi, else whatever's there.
    for iface, level_dbm in entries.items():
        if iface.startswith("wl"):
            return level_dbm
    return next(iter(entries.values()), None)


def _read_db_size_bytes(db_path):
    if not db_path:
        return None
    try:
        return os.path.getsize(db_path)
    except OSError:
        return None


# Bit layout of `vcgencmd get_throttled`'s hex value (documented by the Raspberry Pi
# firmware): the low 3 bits are "right now", the same conditions shifted up by 16 are
# "has happened since boot". The Pi only ever detects *under*-voltage, not over-voltage
# or current - there's no such signal to read.
_THROTTLED_UNDERVOLTAGE_NOW = 0x1
_THROTTLED_THROTTLED_NOW = 0x4
_THROTTLED_UNDERVOLTAGE_EVER = 0x1 << 16
_THROTTLED_THROTTLED_EVER = 0x4 << 16

# The firmware/kernel only ever give us "right now" or "ever since boot" - no timestamp
# for the latter, so a single blip right after boot would otherwise show a warning for
# the entire uptime of the Pi, even once. We track our own "last seen active" instant
# instead (monotonic, so an NTP step can't fool it - same reasoning as meter_reader.py's
# session-age tracking) and only warn if that was within this window.
_UNDERVOLTAGE_RECENT_WINDOW_SECONDS = 4 * 3600
_last_power_issue_monotonic = None


def _read_power_status():
    # Prefer vcgencmd: needs the binary (ships by default on Raspberry Pi OS) and the
    # 'video' group (or root), but tells us whether undervoltage/throttling has *ever*
    # happened since boot, not just whether it's happening at this exact instant - a
    # brief power blip between polls would otherwise go unnoticed.
    try:
        result = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                                 text=True, timeout=2.0)
        if result.returncode == 0:
            _, _, hex_value = result.stdout.strip().partition("=")
            bits = int(hex_value, 16)
            return _with_recency({
                "source": "vcgencmd",
                "undervoltage_now": bool(bits & _THROTTLED_UNDERVOLTAGE_NOW),
                "undervoltage_ever": bool(bits & _THROTTLED_UNDERVOLTAGE_EVER),
                "throttled_now": bool(bits & _THROTTLED_THROTTLED_NOW),
                "throttled_ever": bool(bits & _THROTTLED_THROTTLED_EVER),
            })
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    # Fallback: the kernel's own undervoltage alarm via sysfs - no extra binary or
    # group needed, but only reports the current instantaneous state, not history.
    for name_path in glob.glob("/sys/class/hwmon/hwmon*/name"):
        try:
            with open(name_path) as f:
                if f.read().strip() != "rpi_volt":
                    continue
            alarm_path = os.path.join(os.path.dirname(name_path), "in0_lcrit_alarm")
            with open(alarm_path) as f:
                alarm = int(f.read().strip())
        except (OSError, ValueError):
            continue
        return _with_recency({
            "source": "sysfs",
            "undervoltage_now": bool(alarm),
            "undervoltage_ever": None,
            "throttled_now": None,
            "throttled_ever": None,
        })
    return None


def _with_recency(result):
    # Adds 'issue_recent': whether an undervoltage/throttled condition was observed (by
    # us, personally - see module comment above) within the last
    # _UNDERVOLTAGE_RECENT_WINDOW_SECONDS. Dashboard warning color should key off this,
    # not the raw '..._ever' flags, which stay true for the Pi's entire uptime.
    global _last_power_issue_monotonic
    now_active = bool(result.get("undervoltage_now")) or bool(result.get("throttled_now"))
    ever_flag_set = bool(result.get("undervoltage_ever")) or bool(result.get("throttled_ever"))
    if now_active:
        _last_power_issue_monotonic = time.monotonic()
    elif ever_flag_set and _last_power_issue_monotonic is None:
        # The flag was already set the first time we ever checked - it predates our own
        # polling (e.g. a blip right at boot, before this process started), so we don't
        # know exactly when it happened. Treat it as observed just now rather than
        # warning for the rest of the Pi's uptime; it'll clear after one window instead.
        _last_power_issue_monotonic = time.monotonic()
    result["issue_recent"] = (
        _last_power_issue_monotonic is not None
        and time.monotonic() - _last_power_issue_monotonic < _UNDERVOLTAGE_RECENT_WINDOW_SECONDS
    )
    return result


def get_system_stats(db_path=None):
    return {
        "cpu_load_1m": _read_load_average(),
        "cpu_count": os.cpu_count(),
        "mem_percent": _read_memory_percent(),
        "temp_c": _read_temp_c(),
        "wifi_signal_dbm": _read_wifi_signal_dbm(),
        "db_bytes": _read_db_size_bytes(db_path),
        "power": _read_power_status(),
    }
