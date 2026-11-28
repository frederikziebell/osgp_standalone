import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import clean_history  # noqa: E402
import history  # noqa: E402

T0 = 1_790_000_040


class TestFindBadEnergy(unittest.TestCase):
    def test_monotonic_counter_is_untouched(self):
        rows = [(T0 + 60 * i, 1000.0 + 5 * i) for i in range(50)]
        self.assertEqual(clean_history.find_bad_energy_ts(rows), [])

    def test_cleared_bit_drop_is_flagged(self):
        # 0x000eab03 -> 0x000e2b03: bit 15 cleared.
        rows = [(T0, 961283.0), (T0 + 60, 928515.0), (T0 + 120, 961283.0)]
        self.assertEqual(clean_history.find_bad_energy_ts(rows), [T0 + 60])

    def test_byte_shifted_jump_is_flagged(self):
        # 0x004ffa8f -> 0xc0004ffa: shifted one byte, garbage on top.
        rows = [(T0, 5241487.0), (T0 + 60, 3221245946.0), (T0 + 120, 5241492.0)]
        self.assertEqual(clean_history.find_bad_energy_ts(rows), [T0 + 60])

    def test_corrupt_first_row_does_not_become_the_reference(self):
        rows = [(T0, 3221245946.0)] + [(T0 + 60 * i, 5000.0 + i) for i in range(1, 40)]
        self.assertEqual(clean_history.find_bad_energy_ts(rows), [T0])

    def test_rise_after_a_gap_is_allowed(self):
        # 2 hours offline at 3 kW: +6000 Wh is fine, more than MAX_POWER_W allows is not.
        rows = [(T0, 1000.0), (T0 + 7200, 7000.0), (T0 + 7260, 999999.0)]
        self.assertEqual(clean_history.find_bad_energy_ts(rows), [T0 + 7260])

    def test_nulls_are_skipped(self):
        rows = [(T0, 1000.0), (T0 + 60, None), (T0 + 120, 1001.0)]
        self.assertEqual(clean_history.find_bad_energy_ts(rows), [])


class TestClean(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        os.remove(self.db_path)
        history.init_db(self.db_path)
        good = {"power_w": 158.0, "power_avg_w": 160.0, "power_phase1_w": 57.0,
                "power_phase2_w": 57.0, "power_phase3_w": 44.0}
        for i in range(10):
            snapshot = dict(good, energy_in_wh=5235242.0 + i, energy_out_wh=961283.0)
            if i == 3:
                snapshot.update(power_w=-1174404966.0, power_phase3_w=-1174405079.0)
            if i == 5:
                snapshot.update(power_avg_w=-35791394.0, energy_out_wh=928515.0)
            history.insert_reading(self.db_path, snapshot, now=T0 + 60 * i)

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(self.db_path + suffix):
                os.remove(self.db_path + suffix)

    def _connect(self):
        return sqlite3.connect(self.db_path, isolation_level=None)

    def _nulls(self):
        con = self._connect()
        try:
            return {field: [ts for (ts,) in con.execute(
                        "SELECT ts FROM readings WHERE %s IS NULL ORDER BY ts" % field)]
                    for field in history.HISTORY_FIELDS}
        finally:
            con.close()

    def test_nulls_only_the_corrupt_fields(self):
        con = self._connect()
        try:
            counts = clean_history.clean(con)
        finally:
            con.close()
        self.assertEqual(counts["power_w"], 1)
        self.assertEqual(counts["power_phase3_w"], 1)
        self.assertEqual(counts["power_avg_w"], 1)
        self.assertEqual(counts["energy_out_wh"], 1)
        self.assertEqual(counts["energy_in_wh"], 0)
        nulls = self._nulls()
        self.assertEqual(nulls["power_w"], [T0 + 180])
        self.assertEqual(nulls["power_phase3_w"], [T0 + 180])
        self.assertEqual(nulls["power_phase1_w"], [])
        self.assertEqual(nulls["power_avg_w"], [T0 + 300])
        self.assertEqual(nulls["energy_out_wh"], [T0 + 300])

    def test_dry_run_changes_nothing(self):
        con = self._connect()
        try:
            counts = clean_history.clean(con, dry_run=True)
        finally:
            con.close()
        self.assertEqual(counts["power_w"], 1)
        self.assertTrue(all(not ts for ts in self._nulls().values()))

    def test_second_run_is_a_no_op(self):
        con = self._connect()
        try:
            clean_history.clean(con)
            counts = clean_history.clean(con)
        finally:
            con.close()
        self.assertEqual(sum(counts.values()), 0)

    def test_charts_no_longer_show_the_spike(self):
        con = self._connect()
        try:
            clean_history.clean(con)
        finally:
            con.close()
        points = history.query_history(self.db_path, T0, T0 + 600, 600)
        self.assertEqual(points[0]["power_w"], 158.0)
        self.assertEqual(points[0]["energy_out_wh"], 961283.0)


if __name__ == "__main__":
    unittest.main()
