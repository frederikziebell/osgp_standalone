import os
import sys
import tempfile
import time
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import history  # noqa: E402


def make_snapshot(value):
    return {field: float(value) for field in history.HISTORY_FIELDS}


class HistoryTestCase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        os.remove(self.db_path)  # init_db creates it fresh
        history.init_db(self.db_path)

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            path = self.db_path + suffix
            if os.path.exists(path):
                os.remove(path)


class TestInsertAndQuery(HistoryTestCase):
    def test_insert_truncates_to_the_minute(self):
        history.insert_reading(self.db_path, make_snapshot(1), now=1_700_000_075)
        rows = history.query_history(self.db_path, 1_700_000_000, 1_700_000_120, 60)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["bucket_ts"], 1_700_000_040)

    def test_empty_snapshot_is_not_logged(self):
        wrote = history.insert_reading(self.db_path, {"connected": True, "last_update": "x"},
                                        now=1_700_000_000)
        self.assertFalse(wrote)
        self.assertEqual(history.query_history(self.db_path, 0, 2_000_000_000, 60), [])

    def test_bucket_averages(self):
        base = 1_700_000_000 // 120 * 120  # aligned to the 120s bucket size used below,
        # so consecutive minute-rows pair up predictably instead of straddling buckets.
        for i in range(10):
            history.insert_reading(self.db_path, make_snapshot(i), now=base + i * 60)
        buckets = history.query_history(self.db_path, base, base + 600, 120)
        self.assertEqual(len(buckets), 5)
        self.assertAlmostEqual(buckets[0]["power_w"], 0.5)
        self.assertAlmostEqual(buckets[-1]["power_w"], 8.5)

    def test_query_range_preset_unknown_name(self):
        self.assertIsNone(history.query_range_preset(self.db_path, "decade"))

    def test_query_range_preset_known_name(self):
        history.insert_reading(self.db_path, make_snapshot(1), now=1_700_000_000)
        result = history.query_range_preset(self.db_path, "24h", now=1_700_000_000 + 60)
        self.assertEqual(result["range"], "24h")
        self.assertEqual(result["bucket_seconds"], 300)
        self.assertEqual(len(result["points"]), 1)


class TestCoarsening(HistoryTestCase):
    def _insert_year(self, year, n_days, value=10.0):
        start = int(datetime(year, 1, 1).timestamp())
        for i in range(n_days * 24 * 60):
            history.insert_reading(self.db_path, make_snapshot(value), now=start + i * 60)

    def test_coarsen_year_reduces_resolution_and_keeps_average(self):
        self._insert_year(2025, n_days=2, value=10.0)  # 2*1440 = 2880 raw rows
        rows_after = history.coarsen_year(self.db_path, 2025)
        self.assertEqual(rows_after, 2880 // 5)
        start = int(datetime(2025, 1, 1).timestamp())
        end = int(datetime(2026, 1, 1).timestamp())
        rows = history.query_history(self.db_path, start, end, 300)
        self.assertEqual(len(rows), 2880 // 5)
        for row in rows:
            self.assertAlmostEqual(row["power_w"], 10.0)

    def test_coarsen_year_is_idempotent(self):
        self._insert_year(2025, n_days=1)
        first = history.coarsen_year(self.db_path, 2025)
        second = history.coarsen_year(self.db_path, 2025)
        self.assertEqual(first, second)

    def test_coarsen_year_with_no_data_is_a_noop(self):
        self.assertEqual(history.coarsen_year(self.db_path, 2025), 0)

    def test_maybe_coarsen_picks_year_minus_two(self):
        self._insert_year(2025, n_days=1)
        self._insert_year(2026, n_days=1)
        coarsened = history.maybe_coarsen_old_years(self.db_path, now=datetime(2027, 1, 1))
        self.assertEqual(coarsened, 2025)

        start_2025 = int(datetime(2025, 1, 1).timestamp())
        end_2025 = int(datetime(2026, 1, 1).timestamp())
        start_2026 = end_2025
        end_2026 = int(datetime(2027, 1, 1).timestamp())

        self.assertEqual(len(history.query_history(self.db_path, start_2025, end_2025, 300)),
                          1 * 1440 // 5)
        # 2026 must be untouched - still at 1-minute resolution.
        self.assertEqual(len(history.query_history(self.db_path, start_2026, end_2026, 60)),
                          1 * 1440)

    def test_maybe_coarsen_is_idempotent_across_calls(self):
        self._insert_year(2025, n_days=1)
        now = datetime(2027, 1, 1)
        first = history.maybe_coarsen_old_years(self.db_path, now=now)
        second = history.maybe_coarsen_old_years(self.db_path, now=now)
        self.assertEqual(first, 2025)
        self.assertIsNone(second)

    def test_maybe_coarsen_leaves_year_minus_one_untouched(self):
        # Only the year exactly two years back is eligible - a year that's merely
        # "previous" (one year back) must be left alone even though nothing else
        # exists yet for the actually-eligible year.
        self._insert_year(2026, n_days=1)
        history.maybe_coarsen_old_years(self.db_path, now=datetime(2027, 1, 1))
        start_2026 = int(datetime(2026, 1, 1).timestamp())
        end_2026 = int(datetime(2027, 1, 1).timestamp())
        self.assertEqual(len(history.query_history(self.db_path, start_2026, end_2026, 60)),
                          1 * 1440)

    def test_maybe_coarsen_on_empty_database_is_safe(self):
        result = history.maybe_coarsen_old_years(self.db_path, now=datetime(2027, 1, 1))
        self.assertEqual(result, 2025)  # marked as checked, even though there was nothing to do
        self.assertEqual(history.query_history(self.db_path, 0, 2_000_000_000, 3600), [])


class TestBars(HistoryTestCase):
    """Bars follow the local clock, so these pin the timezone to one with DST."""

    @classmethod
    def setUpClass(cls):
        cls._old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()

    @classmethod
    def tearDownClass(cls):
        if cls._old_tz is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = cls._old_tz
        time.tzset()

    def _local(self, *args):
        return int(datetime(*args).timestamp())

    def _insert(self, ts, power, energy_in, energy_out=0.0):
        snapshot = {f: float(power) for f in history.POWER_FIELDS}
        snapshot.update(energy_in_wh=float(energy_in), energy_out_wh=float(energy_out))
        history.insert_reading(self.db_path, snapshot, now=ts)

    def test_unknown_range(self):
        self.assertIsNone(history.query_bars(self.db_path, "decade"))

    def test_bar_counts_and_local_alignment(self):
        now = self._local(2026, 11, 26, 14, 37)  # a Thursday
        expected_last_start = {
            "24h": self._local(2026, 11, 26, 14),
            "week": self._local(2026, 11, 26, 12),
            "month": self._local(2026, 11, 26),
            "year": self._local(2026, 11, 23),  # Monday
        }
        for name, (_, count) in history.BAR_PRESETS.items():
            bars = history.query_bars(self.db_path, name, now=now)["bars"]
            self.assertEqual(len(bars), count, name)
            self.assertEqual(bars[-1]["start_ts"], expected_last_start[name], name)
            self.assertGreater(bars[-1]["end_ts"], now, name)
            for a, b in zip(bars, bars[1:]):
                self.assertEqual(a["end_ts"], b["start_ts"], name)

    def test_day_bars_follow_dst(self):
        # 2026-10-25 is the day Europe/Berlin falls back: 25 hours long.
        now = self._local(2026, 10, 26, 12)
        bars = history.query_bars(self.db_path, "month", now=now)["bars"]
        dst_day = [b for b in bars if b["start_ts"] == self._local(2026, 10, 25)][0]
        self.assertEqual(dst_day["end_ts"] - dst_day["start_ts"], 25 * 3600)

    def test_hour_bars_average_power_and_sum_energy(self):
        hour = self._local(2026, 11, 26, 10)
        self._insert(hour - 60, 999, 1000)  # before the window: the energy baseline
        for i in range(60):
            self._insert(hour + 3600 * 13 + 60 * i, 100 if i < 30 else 300, 1010 + i)
        bars = history.query_bars(self.db_path, "24h", now=hour + 3600 * 23 + 1)["bars"]
        self.assertEqual(bars[0]["start_ts"], hour)
        self.assertIsNone(bars[0]["power_w"])
        self.assertIsNone(bars[0]["energy_in_wh"])
        bar = bars[13]
        self.assertAlmostEqual(bar["power_w"], 200.0)
        # Measured from the last reading before the window, not the bar's first one.
        self.assertEqual(bar["energy_in_wh"], 1069 - 1000)
        self.assertEqual(bar["energy_out_wh"], 0.0)

    def test_energy_spans_bar_boundaries(self):
        day = self._local(2026, 11, 20)
        for hour, energy in ((10, 100), (11, 150), (34, 400), (35, 410)):
            self._insert(day + 3600 * hour, 0, energy)
        bars = history.query_bars(self.db_path, "month", now=day + 3600 * 36)["bars"]
        by_start = {b["start_ts"]: b for b in bars}
        self.assertEqual(by_start[day]["energy_in_wh"], 50)  # first reading is the baseline
        self.assertEqual(by_start[day + 86400]["energy_in_wh"], 410 - 150)

    def test_null_fields_are_ignored(self):
        hour = self._local(2026, 11, 26, 10)
        self._insert(hour, 100, 1000)
        history.insert_reading(self.db_path, {"power_w": None, "energy_in_wh": None,
                                              "power_phase1_w": 5.0}, now=hour + 60)
        bars = history.query_bars(self.db_path, "24h", now=hour + 120)["bars"]
        self.assertAlmostEqual(bars[-1]["power_w"], 100.0)
        self.assertAlmostEqual(bars[-1]["power_phase1_w"], 52.5)


class TestMeterReading(HistoryTestCase):
    def _insert(self, ts, energy_in):
        history.insert_reading(self.db_path, {"energy_in_wh": energy_in, "power_w": 1.0}, now=ts)

    def test_exact_match(self):
        self._insert(T_MIDNIGHT - 60, 999.0)
        self._insert(T_MIDNIGHT, 1000.0)
        self.assertEqual(history.meter_reading_at(self.db_path, T_MIDNIGHT),
                         {"value": 1000.0, "ts": T_MIDNIGHT})

    def test_nearest_reading_on_either_side(self):
        self._insert(T_MIDNIGHT - 3600, 990.0)
        self._insert(T_MIDNIGHT + 600, 1001.0)
        self.assertEqual(history.meter_reading_at(self.db_path, T_MIDNIGHT),
                         {"value": 1001.0, "ts": T_MIDNIGHT + 600})

    def test_nulled_rows_are_skipped(self):
        self._insert(T_MIDNIGHT - 120, 998.0)
        self._insert(T_MIDNIGHT, None)
        self.assertEqual(history.meter_reading_at(self.db_path, T_MIDNIGHT),
                         {"value": 998.0, "ts": T_MIDNIGHT - 120})

    def test_nothing_close_enough(self):
        self._insert(T_MIDNIGHT - 2 * 86400, 900.0)
        self.assertIsNone(history.meter_reading_at(self.db_path, T_MIDNIGHT))


T_MIDNIGHT = 1_795_820_400


if __name__ == "__main__":
    unittest.main()
