# EcoTracker-backed history logger + dashboard

This branch replaces the Raspberry-Pi-plus-optical-probe setup on `main` with something
much simpler: an [EcoTracker](https://www.ecotracker.de/) whose firmware gained native
support for reading certain OSGP smart meters directly, over its own IR sensor. That
means it can report your live meter readings itself, over plain HTTP on your LAN
(`http://<ecotracker-ip>/v1/json`) - no separate device wired to the meter's optical
port needed at all.

This tool polls that endpoint, logs the readings to a local SQLite history file, and
serves the same kind of live-readings dashboard the `main` branch does - just as a
small, standalone service that can run on *any* always-on Linux box on the same LAN as
the EcoTracker (a Pi is one option, but no longer a requirement; nothing here talks to a
serial port).

## Install

```bash
cp config.properties.example config.properties
nano config.properties               # set your EcoTracker's IP address or hostname
./run.sh
```

No third-party dependencies - everything here, including talking to the EcoTracker, is
just the Python standard library (`urllib.request` for the HTTP GET). `./run.sh` picks
up `venv/bin/python3` if you'd rather use a virtualenv. You can also run it directly:

```bash
python3 main.py config.properties
```

Ctrl+C (or `systemctl stop`) shuts it down cleanly.

## Running as a service

To have it start on boot and restart on failure:

```bash
sudo ./service.sh install          # generates and enables the systemd unit
sudo ./service.sh start
sudo ./service.sh status           # or: journalctl -u ecotracker-reader -f
sudo ./service.sh stop
sudo ./service.sh restart
sudo ./service.sh uninstall
```

The generated unit runs `run.sh` directly out of **this checkout** — there's no
separate copy-to-`/opt` step, so this directory becomes the live deployment once
installed. That has one consequence: don't delete or move it while the service is
installed.

- To update: `git pull` here, then `sudo ./service.sh restart`.
- To relocate or remove this checkout: `sudo ./service.sh uninstall` first, then
  move/delete the directory (and `install` again from the new location if needed).

`install` refuses to run as root directly (use `sudo` from a normal user account - no
special group membership is needed, unlike the serial-port setup on `main`) and refuses
to take over a service that's already installed pointing at a *different* checkout, so a
stray second clone can't silently hijack it.

## Live dashboard

Served over plain HTTP with no authentication. With the default config, visit
`http://<this-host>:8080/` from any device on the same LAN to see current total power,
per-phase power, and cumulative energy in/out, refreshed every 2 seconds (the EcoTracker
itself only refreshes its own reading roughly every 10s - see `pollIntervalSeconds`
below - so the dashboard just re-displays the latest cached value between refreshes,
without hammering the EcoTracker).

It's built on Python's standard library only (no Flask etc.), so there's nothing extra
to install. There's also no authentication — anyone who can reach the port can view live
readings — so either trust your LAN, set `webBind=127.0.0.1` and reach it over an SSH
tunnel/VPN instead, or set `webEnabled=false` to turn it off entirely. See
`config.properties.example` for the `web*` keys.

The dashboard footer also shows the EcoTracker's own reported WiFi network and signal
strength, and how old *its* underlying meter reading is (`agePower` in its API) - a
separate freshness signal from our own poll succeeding, since the EcoTracker can keep
answering HTTP requests with stale cached data if it loses contact with the meter itself.

### History and charts

The dashboard also has a history chart (24h / week / month / year, switchable per
metric) backed by a single SQLite file (`history.sqlite3` by default) — no separate
database server. A row is logged once a minute (`historySampleSeconds`), independent of
how often the EcoTracker itself is polled: once-a-minute is ~525k rows/year (tens of MB)
and every chart range query still comes back in well under a second, even after years of
accumulated history — queries only ever scan the rows inside the requested window, not
the whole table.

A Line/Bars switch next to the range buttons turns the chart into a bar chart that
summarizes each period: one bar per hour (24h), per 4 hours (week), per day (month) or
per week (year), aligned to the local clock (days start at midnight, weeks on Monday).
Power metrics show the average power over the period; the energy metrics show the energy
used (or exported) in it, in kWh, rather than the ever-growing counter itself.

Below the chart, "Meter reading on <date>" looks up the import counter (energy in) at
00:00 of the chosen day, floored to whole kWh - handy when the electricity company asks
for a meter reading for a past date. If nothing was logged exactly at midnight, the
nearest reading within 24 hours is shown, together with when it was logged.

To keep the file bounded over many years without losing the shape of old data, once a
calendar year becomes more than a year old its rows are automatically consolidated from
1-minute to 5-minute resolution (checked once a day; safe to run more than once). For
example, once 2027 starts, 2025 gets coarsened — 2026 stays at full 1-minute resolution
for another year, since it isn't a full year old yet. This is a one-way operation: the
underlying 1-minute detail for that year is gone afterwards, just like the classic
RRDtool/Graphite/Prometheus approach to bounding long-term monitoring storage, but
implemented as a couple of plain SQL statements in `history.py` instead of a separate
round-robin-database engine.

Set `historyEnabled=false` to turn logging off entirely (the live dashboard still
works without it).

### System health

The dashboard also shows a small, muted CPU-load / memory / temperature readout next
to the connection status dot — deliberately out of the way, since it's meant for
spotting a problem with the machine running this service (e.g. it running hot in an
enclosure), not for staring at. Numbers only turn orange/red if they cross a threshold
(temp >70°C/80°C, load average > 1x/2x core count, memory >85%/95% used) — otherwise
they stay small and grey. No dependency beyond the standard library: reads
`/proc/meminfo`, `os.getloadavg()`, and `/sys/class/thermal/thermal_zone*/temp`
(Linux only - this is about the host this service runs on, unrelated to the
EcoTracker's own WiFi info shown in the dashboard footer, above).

A few more stats round it out:

- **WiFi signal** — shown as dBm (e.g. `WiFi -52 dBm`), read from `/proc/net/wireless`
  for whichever interface is actually carrying the default route (via
  `/proc/net/route`), not just the first WiFi interface the kernel happens to list —
  matters if you ever have two at once (e.g. an onboard chip plus a USB adapter added
  for better reception), so a still-up-but-idle interface can't get reported forever.
  Omitted entirely on a wired connection. Turns orange below -70 dBm, red below -80 dBm.
- **`db`** — the size of the history SQLite file on disk, so you can see storage growth
  (and confirm the yearly coarsening described above is actually keeping it bounded).
- **Power supply status** — on a Raspberry Pi, the firmware only ever detects
  *under*-voltage (there's no over-voltage/over-current signal to read). Uses
  `vcgencmd get_throttled` when available (needs the `video` group, or root —
  `sudo usermod -a -G video $USER`), since it distinguishes "under-voltage right now"
  from "under-voltage has happened since boot," catching a brief power blip a
  5-second poll would otherwise miss; falls back to the kernel's own sysfs alarm
  (`in0_lcrit_alarm` under the `rpi_volt` hwmon device, no extra group needed) if
  `vcgencmd` isn't usable, which only reports the current instant. Shows plain "power
  OK" until either signals a problem, and nothing at all on non-Pi hardware where
  neither source exists.

  The firmware's own "ever" flag is sticky for the Pi's entire uptime - a single blip
  right after boot would otherwise show a warning forever. `sysinfo.py` tracks its own
  "last seen active" timestamp instead (monotonic clock) and only shows the yellow
  warning if that was within the last 4 hours; a real-time under-voltage/throttling
  event still turns it red immediately regardless of history.

## Files

| File | Purpose |
| --- | --- |
| `main.py` | Entry point - config parsing, wiring the reader/history/dashboard together |
| `ecotracker_reader.py` | Polls the EcoTracker's `/v1/json` endpoint |
| `dashboard.py` | LAN live-readings dashboard |
| `history.py` | SQLite history logging, coarsening, and chart queries |
| `clean_history.py` | One-off cleanup of corrupt readings from the 2026 EcoTracker firmware bug |
| `sysinfo.py` | CPU load / memory / temperature / WiFi stats for the dashboard |
| `service.sh` | systemd service install/start/stop/restart/uninstall |
| `tests/` | see below |

`meter_reader.py`, `c1218.py`, `crc16.py`, `tests/fake_serial.py` and
`tests/test_port.py` are leftover from the `main` branch's OSGP-over-serial approach.
Nothing on this branch imports them anymore, and `tests/test_port.py` is no longer run
by the pre-commit hook either - they're unused dead code, kept only because removing
files needed explicit approval this session didn't have yet. Safe to delete if you
don't need the serial-based approach as a fallback.

## Config

See `config.properties.example` for the full set of keys with explanations. The two
that matter most:

- `ecotrackerHost` — your EcoTracker's IP address or hostname on the LAN.
- `pollIntervalSeconds` (default `10`) — how often to poll it. The EcoTracker only
  refreshes its own reading about every 10s, so polling faster doesn't get you
  anything newer, just more identical requests.

## Cleaning up corrupt readings

Between 2026-09-25 and 2026-11-13 the EcoTracker firmware sporadically reported corrupt
values (millions of watts, energy counters stepping backwards), which flattened the
charts into a few spikes. `clean_history.py` sets those fields to NULL (the charts skip
NULLs):

```bash
python3 clean_history.py --dry-run history.sqlite3   # report what would change
python3 clean_history.py history.sqlite3             # back up, clean, VACUUM
```

It writes a timestamped `.bak-*` copy first, and running it again is a no-op once the
data is clean. If it starts finding new corrupt values, the firmware bug is back.

## Tests

```bash
python3 tests/test_ecotracker_reader.py   # unit tests, mocked HTTP responses
python3 tests/test_history.py             # SQLite history logging/coarsening/queries
python3 tests/test_clean_history.py       # detection of corrupt historical readings
python3 tests/run_integration.py          # full run against a real local fake EcoTracker server
```

The integration test starts a real `http.server` on localhost standing in for the
EcoTracker, runs `main.py` against it end-to-end, queries the dashboard's own
`/api/live` and `/api/history` endpoints mid-run to confirm the data actually came from
the fake server (not just that nothing crashed), then sends SIGINT to check the clean
shutdown path.

Nothing runs these automatically on its own — there's no CI and no build step (this
isn't a package with an install/build process; it's just scripts run directly). A
tracked pre-commit hook is included (`githooks/pre-commit`) that runs the test suite
before each commit and blocks it on failure; since git doesn't read hooks from a
tracked directory by default, opt in once per clone with:

```bash
git config core.hooksPath githooks
```
