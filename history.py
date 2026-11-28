"""SQLite-backed history logging for the live meter readings.

Design (see README for the full rationale):
 - One row per minute (decoupled from the meter's ~2s poll rate), keyed by unix epoch
   truncated to the minute. At that rate a year is ~525k rows / ~60MB - trivial for
   SQLite, and indexed range queries stay fast regardless of how much history has
   accumulated in total, since only the requested time window is ever scanned.
 - Chart views (24h/week/month/year) are answered by an on-the-fly bucketed SQL
   GROUP BY rather than pre-computed rollup tables - see RANGE_PRESETS.
 - Once a calendar year is more than a year in the past (i.e. at the start of each new
   year, the year before last), its raw 1-minute rows are consolidated down to 5-minute
   averages in place. This is a one-way, one-time-per-year operation tracked in
   coarsen_log so it's safe to check on every startup/day without redoing work.
"""

import bisect
import logging
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta

logger = logging.getLogger("History")

# Keep in sync with the keys EcoTrackerReader.get_snapshot() populates from the
# EcoTracker's /v1/json response - these are the only fields actually persisted (not
# 'connected'/'last_update'/'age_power_ms'/'rssi_dbm'/'ssid' bookkeeping/diagnostics).
HISTORY_FIELDS = [
    "power_w",
    "power_avg_w",
    "power_phase1_w",
    "power_phase2_w",
    "power_phase3_w",
    "energy_in_wh",
    "energy_out_wh",
]

# name -> (lookback seconds, bucket size seconds). Bucket sizes are chosen so each
# view stays in the low hundreds of points (fast to query, cheap to draw, still
# detailed enough to be useful) - see the benchmark in the project history for the
# actual query-time numbers these were picked against.
RANGE_PRESETS = {
    "24h": (24 * 3600, 300),
    "week": (7 * 24 * 3600, 900),
    "month": (30 * 24 * 3600, 3600),
    "year": (365 * 24 * 3600, 86400),
}

# How far back a coarsened year stays consolidated into, once it's eligible.
COARSEN_BUCKET_SECONDS = 300

_COLUMNS_SQL = ", ".join("%s REAL" % f for f in HISTORY_FIELDS)
_FIELD_LIST_SQL = ", ".join(HISTORY_FIELDS)
_AVG_LIST_SQL = ", ".join("AVG(%s) AS %s" % (f, f) for f in HISTORY_FIELDS)
_INSERT_PLACEHOLDERS_SQL = ", ".join("?" * (len(HISTORY_FIELDS) + 1))


def _connect(db_path):
    con = sqlite3.connect(db_path, timeout=5.0)
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db(db_path):
    con = _connect(db_path)
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS readings (ts INTEGER PRIMARY KEY, %s)" % _COLUMNS_SQL
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS coarsen_log ("
            "year INTEGER PRIMARY KEY, coarsened_at TEXT NOT NULL, rows_after INTEGER NOT NULL)"
        )
        con.commit()
    finally:
        con.close()


def insert_reading(db_path, snapshot, now=None):
    """Logs one minute-resolution sample from a reader.get_snapshot() dict.

    Does nothing if the snapshot has no readings yet (e.g. before the first
    successful table28/23 read). Returns whether a row was written.
    """
    values = [snapshot.get(field) for field in HISTORY_FIELDS]
    if all(value is None for value in values):
        return False
    ts = int((now if now is not None else time.time()) // 60) * 60
    con = _connect(db_path)
    try:
        with con:
            con.execute(
                "INSERT OR REPLACE INTO readings (ts, %s) VALUES (%s)"
                % (_FIELD_LIST_SQL, _INSERT_PLACEHOLDERS_SQL),
                [ts] + values,
            )
    finally:
        con.close()
    return True


def query_history(db_path, since_ts, until_ts, bucket_seconds):
    """Returns a list of {'ts': bucket_start, field: avg_value, ...} dicts, one per
    non-empty bucket in [since_ts, until_ts), ordered oldest first."""
    con = _connect(db_path)
    try:
        cur = con.execute(
            "SELECT (ts - ts %% ?) AS bucket_ts, %s FROM readings "
            "WHERE ts >= ? AND ts < ? GROUP BY bucket_ts ORDER BY bucket_ts"
            % _AVG_LIST_SQL,
            (bucket_seconds, since_ts, until_ts),
        )
        columns = [d[0] for d in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]
    finally:
        con.close()


def query_range_preset(db_path, range_name, now=None):
    preset = RANGE_PRESETS.get(range_name)
    if preset is None:
        return None
    span_seconds, bucket_seconds = preset
    until_ts = int(now if now is not None else time.time())
    since_ts = until_ts - span_seconds
    return {
        "range": range_name,
        "bucket_seconds": bucket_seconds,
        "points": query_history(db_path, since_ts, until_ts, bucket_seconds),
    }


# Bar-chart views: name -> (bar period, number of bars). Bars line up with the local
# clock (whole hours, 00/04/08/... for 4h, midnight for days, Monday midnight for weeks),
# so a "day" bar really is that calendar day, not a 24h window shifted by the UTC offset.
BAR_PRESETS = {
    "24h": ("hour", 24),
    "week": ("4h", 42),
    "month": ("day", 30),
    "year": ("week", 52),
}

POWER_FIELDS = [f for f in HISTORY_FIELDS if not f.startswith("energy_")]
ENERGY_FIELDS = [f for f in HISTORY_FIELDS if f.startswith("energy_")]


def _bar_starts(period, count, now):
    """Start timestamps of the last `count` bars, oldest first, plus the end of the
    current (still running) one - so bar i spans [result[i], result[i + 1])."""
    if period == "hour":
        # Hours are stepped in epoch time, not local wall-clock time, so the DST
        # changeover hour doesn't come out as a duplicate or a gap. Assumes the local
        # UTC offset is a whole number of hours, like every European zone.
        current = int(now) // 3600 * 3600
        return [current + 3600 * i for i in range(-count + 1, 2)]
    local_now = datetime.fromtimestamp(now)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "4h":
        current = day_start.replace(hour=local_now.hour // 4 * 4)
        step = timedelta(hours=4)
    elif period == "day":
        current, step = day_start, timedelta(days=1)
    elif period == "week":
        current, step = day_start - timedelta(days=local_now.weekday()), timedelta(days=7)
    else:
        raise ValueError("unknown bar period: %r" % period)
    # Naive local datetimes, converted one by one, so a day spanning a DST change is
    # 23 or 25 hours long instead of the bars drifting off midnight.
    return [int((current + step * i).timestamp()) for i in range(-count + 1, 2)]


def query_bars(db_path, range_name, now=None):
    """Bar-chart summary for one of BAR_PRESETS: per bar, the average of each power field
    and the energy used (Wh) according to each energy counter. A bar with no readings, or
    a field with only NULLs in it, gets None for that field."""
    preset = BAR_PRESETS.get(range_name)
    if preset is None:
        return None
    period, count = preset
    now = int(now if now is not None else time.time())
    starts = _bar_starts(period, count, now)
    since_ts, until_ts = starts[0], starts[-1]

    # Pre-aggregate to hours in SQL (a year is ~8.8k hours instead of ~525k rows), then
    # fold the hours into bars here. Every bar boundary is a whole local hour, so no hour
    # straddles two bars. Sums and counts rather than averages, so hours with fewer
    # readings (e.g. after an outage) are weighted correctly within a bar.
    select = ", ".join(
        ["SUM(%s), COUNT(%s)" % (f, f) for f in POWER_FIELDS]
        + ["MIN(%s), MAX(%s)" % (f, f) for f in ENERGY_FIELDS])
    con = _connect(db_path)
    try:
        hours = con.execute(
            "SELECT (ts - ts % 3600) AS hour_ts, " + select + " FROM readings "
            "WHERE ts >= ? AND ts < ? GROUP BY hour_ts ORDER BY hour_ts",
            (since_ts, until_ts),
        ).fetchall()
        # Each energy counter's last reading before the window, so the first bar's
        # consumption is measured from there rather than from its own first reading.
        previous_energy = {
            f: (con.execute(
                "SELECT %s FROM readings WHERE ts < ? AND %s IS NOT NULL "
                "ORDER BY ts DESC LIMIT 1" % (f, f), (since_ts,)).fetchone() or [None])[0]
            for f in ENERGY_FIELDS
        }
    finally:
        con.close()

    bars = [{"start_ts": starts[i], "end_ts": starts[i + 1], "_power": {}, "_energy": {}}
            for i in range(count)]
    for row in hours:
        index = bisect.bisect_right(starts, row[0]) - 1
        if not 0 <= index < count:
            continue
        bar = bars[index]
        col = 1
        for f in POWER_FIELDS:
            total, n = row[col], row[col + 1]
            col += 2
            if n:
                acc = bar["_power"].setdefault(f, [0.0, 0])
                acc[0] += total
                acc[1] += n
        for f in ENERGY_FIELDS:
            low, high = row[col], row[col + 1]
            col += 2
            if high is not None:
                acc = bar["_energy"].setdefault(f, [low, high])
                acc[0], acc[1] = min(acc[0], low), max(acc[1], high)

    for bar in bars:
        power, energy = bar.pop("_power"), bar.pop("_energy")
        for f in POWER_FIELDS:
            bar[f] = power[f][0] / power[f][1] if f in power else None
        for f in ENERGY_FIELDS:
            if f not in energy:
                bar[f] = None
                continue
            low, high = energy[f]
            # The counter only goes up, so its maximum is the bar's last reading.
            reference = previous_energy[f] if previous_energy[f] is not None else low
            bar[f] = max(high - reference, 0.0)
            previous_energy[f] = high
    return {"range": range_name, "period": period, "bars": bars}


# How far from the requested time a meter reading may be and still count for it - e.g.
# if logging was down across midnight, a reading from 00:20 is still the right kWh.
METER_READING_MAX_DISTANCE_SECONDS = 24 * 3600


def meter_reading_at(db_path, ts, max_distance=METER_READING_MAX_DISTANCE_SECONDS):
    """The import counter (energy_in_wh) as close as possible to `ts`, as {'value': Wh,
    'ts': when that reading was logged}, or None if there's no reading within
    max_distance. The nearest reading on either side wins, so a missing or nulled row
    exactly at `ts` doesn't leave a gap."""
    con = _connect(db_path)
    try:
        candidates = [
            con.execute(
                "SELECT ts, energy_in_wh FROM readings WHERE ts %s ? AND energy_in_wh "
                "IS NOT NULL ORDER BY ts %s LIMIT 1" % (op, order), (ts,)).fetchone()
            for op, order in (("<=", "DESC"), (">=", "ASC"))
        ]
    finally:
        con.close()
    candidates = [c for c in candidates if c is not None and abs(c[0] - ts) <= max_distance]
    if not candidates:
        return None
    reading_ts, value = min(candidates, key=lambda c: abs(c[0] - ts))
    return {"value": value, "ts": reading_ts}


def coarsen_year(db_path, year):
    """Consolidates every raw row in the given calendar year (local time) down to
    COARSEN_BUCKET_SECONDS-resolution averages, in a single transaction. Safe to call
    more than once for the same year - re-coarsening already-coarsened rows is a no-op
    (averaging 5-minute buckets by 5-minute buckets yields the same rows back)."""
    year_start = int(datetime(year, 1, 1).timestamp())
    year_end = int(datetime(year + 1, 1, 1).timestamp())
    con = _connect(db_path)
    try:
        with con:
            rows = con.execute(
                "SELECT (ts - ts %% ?) AS bucket_ts, %s FROM readings "
                "WHERE ts >= ? AND ts < ? GROUP BY bucket_ts"
                % _AVG_LIST_SQL,
                (COARSEN_BUCKET_SECONDS, year_start, year_end),
            ).fetchall()
            con.execute("DELETE FROM readings WHERE ts >= ? AND ts < ?", (year_start, year_end))
            if rows:
                con.executemany(
                    "INSERT INTO readings (ts, %s) VALUES (%s)"
                    % (_FIELD_LIST_SQL, _INSERT_PLACEHOLDERS_SQL),
                    rows,
                )
            con.execute(
                "INSERT OR REPLACE INTO coarsen_log (year, coarsened_at, rows_after) "
                "VALUES (?, ?, ?)",
                (year, datetime.now().isoformat(timespec="seconds"), len(rows)),
            )
    finally:
        con.close()
    return len(rows)


def maybe_coarsen_old_years(db_path, now=None):
    """Coarsens the year that just became more than a year old, if it hasn't been
    already. E.g. on any day in 2027, 2025 is eligible (2026 is not yet - it's still
    less than a year old). Returns the year coarsened, or None if nothing was due."""
    now = now or datetime.now()
    target_year = now.year - 2
    if target_year < 1970:
        return None
    con = _connect(db_path)
    try:
        already_done = con.execute(
            "SELECT 1 FROM coarsen_log WHERE year = ?", (target_year,)
        ).fetchone()
    finally:
        con.close()
    if already_done:
        return None
    rows_after = coarsen_year(db_path, target_year)
    logger.info("Coarsened %d history to %ds resolution (%d buckets remain)",
                target_year, COARSEN_BUCKET_SECONDS, rows_after)
    return target_year


class HistoryLogger:
    """Background thread that samples the reader once a minute and does the once-a-day
    check for a newly-eligible year to coarsen."""

    def __init__(self, reader, db_path, sample_interval_seconds=60):
        self._reader = reader
        self._db_path = db_path
        self._sample_interval_seconds = (sample_interval_seconds
                                          if sample_interval_seconds > 0 else 60)
        self._stop_requested = threading.Event()
        self._thread = threading.Thread(target=self._run, name="HistoryLogger", daemon=True)
        init_db(db_path)

    def start(self):
        self._thread.start()
        logger.info("History logging to %s every %ds", self._db_path,
                    self._sample_interval_seconds)

    def stop(self):
        self._stop_requested.set()
        self._thread.join(timeout=5.0)

    def _run(self):
        last_coarsen_check = None
        while not self._stop_requested.is_set():
            try:
                snapshot = self._reader.get_snapshot()
                if snapshot.get("connected"):
                    insert_reading(self._db_path, snapshot)
            except sqlite3.Error as e:
                logger.warning("Failed to log a history sample: %s", e)

            today = date.today()
            if today != last_coarsen_check:
                last_coarsen_check = today
                try:
                    maybe_coarsen_old_years(self._db_path)
                except sqlite3.Error as e:
                    logger.warning("Failed to check/coarsen old history: %s", e)

            self._stop_requested.wait(self._sample_interval_seconds)
