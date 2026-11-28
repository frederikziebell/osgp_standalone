"""One-off cleanup of corrupt readings in the history database.

Between 2026-09-25 and 2026-11-13 the EcoTracker firmware sporadically reported corrupt
32-bit values: either a garbage top byte / a frame shifted by one byte (giving readings
of millions or billions of watts), or single bits cleared (giving plausible-looking but
wrong values - most visible as the energy counters briefly stepping backwards). Since the
charts are bucketed with AVG(), one such value flattens a whole view into a spike.

Corrupt fields are set to NULL rather than deleting rows: usually only one field of a row
is bad, and both AVG() and the dashboard chart already skip NULLs.

Detection:
 - power fields: |value| > MAX_POWER_W. The real values never get anywhere near it, while
   the corrupt ones are orders of magnitude above it, so there is no grey zone.
 - energy counters: they only ever go up, so a value is kept only if it is at least the
   last accepted value and has not risen faster than MAX_POWER_W allows. This also catches
   the cleared-bit corruption, which a plain threshold can't.

Not detectable: a cleared bit in a power value that stays plausible (e.g. 1626 W read as
602 W). Those show up as brief dips, not spikes.

Usage:
    python3 clean_history.py [--dry-run] [--no-backup] [--no-vacuum] [history.sqlite3]

Runs in one short transaction, so it is safe while the service is running (the logger
just waits for the lock), but stopping the service first is still the cautious option.
Running it again is a no-op once the data is clean.
"""

import argparse
import logging
import os
import sqlite3
import sys
from datetime import datetime

logger = logging.getLogger("CleanHistory")

# Far above anything a household connection draws (the real maximum in the data is ~6 kW),
# far below the corrupt values (millions and up).
MAX_POWER_W = 25000

POWER_FIELDS = ["power_w", "power_avg_w", "power_phase1_w", "power_phase2_w",
                "power_phase3_w"]
ENERGY_FIELDS = ["energy_in_wh", "energy_out_wh"]

# The energy check needs a trusted starting value, so a corrupt first row can't become
# the reference everything else is measured against: it starts at the first value that
# at least half of the next ANCHOR_WINDOW values are consistent with.
ANCHOR_WINDOW = 10
# Slack for the counter's whole-Wh resolution and small timing jitter between samples.
ENERGY_SLACK_WH = 2


def _consistent(prev_ts, prev_value, ts, value, max_power_w):
    """Whether a monotonic counter could have gone from prev_value to value in that time."""
    hours = max(ts - prev_ts, 60) / 3600
    return prev_value <= value <= prev_value + max_power_w * hours + ENERGY_SLACK_WH


def _find_anchor(rows, max_power_w):
    for i, (ts, value) in enumerate(rows):
        following = rows[i + 1:i + 1 + ANCHOR_WINDOW]
        agreeing = sum(_consistent(ts, value, t, v, max_power_w) for t, v in following)
        if agreeing * 2 >= len(following):
            return i
    return len(rows) - 1


def find_bad_energy_ts(rows, max_power_w=MAX_POWER_W):
    """Given (ts, value) pairs ordered by ts, returns the timestamps whose value can't be a
    real reading of a monotonic energy counter. NULL values are skipped."""
    rows = [(ts, value) for ts, value in rows if value is not None]
    if not rows:
        return []
    anchor = _find_anchor(rows, max_power_w)
    bad = [ts for ts, _ in rows[:anchor]]
    good_ts, good_value = rows[anchor]
    for ts, value in rows[anchor + 1:]:
        if _consistent(good_ts, good_value, ts, value, max_power_w):
            good_value, good_ts = value, ts
        else:
            bad.append(ts)
    return bad


def clean(con, max_power_w=MAX_POWER_W, dry_run=False):
    """Sets corrupt fields to NULL. Returns {field: number of values nulled (or that would
    be, with dry_run)}. Commits unless dry_run."""
    counts = {}
    # IMMEDIATE takes the write lock up front, so the logger can't insert a row between
    # reading the energy counters and writing the result back.
    con.execute("BEGIN IMMEDIATE")
    try:
        for field in POWER_FIELDS:
            counts[field] = con.execute(
                "UPDATE readings SET %s = NULL WHERE abs(%s) > ?" % (field, field),
                (max_power_w,),
            ).rowcount
        for field in ENERGY_FIELDS:
            rows = con.execute(
                "SELECT ts, %s FROM readings ORDER BY ts" % field).fetchall()
            bad = find_bad_energy_ts(rows, max_power_w)
            con.executemany("UPDATE readings SET %s = NULL WHERE ts = ?" % field,
                            [(ts,) for ts in bad])
            counts[field] = len(bad)
        if dry_run:
            con.rollback()
        else:
            con.commit()
    except BaseException:
        con.rollback()
        raise
    return counts


def backup(db_path):
    """Copies the database (WAL contents included) next to it, via SQLite's backup API."""
    backup_path = "%s.bak-%s" % (db_path, datetime.now().strftime("%Y%m%d-%H%M%S"))
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(backup_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return backup_path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Null out corrupt history readings.")
    parser.add_argument("db_path", nargs="?", default="history.sqlite3")
    parser.add_argument("--dry-run", action="store_true",
                        help="only report what would be changed")
    parser.add_argument("--no-backup", action="store_true",
                        help="don't write a .bak copy first")
    parser.add_argument("--no-vacuum", action="store_true",
                        help="don't VACUUM afterwards")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if not os.path.exists(args.db_path):
        logger.error("No such database: %s", args.db_path)
        return 1

    if not args.dry_run and not args.no_backup:
        logger.info("Backup written to %s", backup(args.db_path))

    # isolation_level=None: transactions are managed explicitly in clean().
    con = sqlite3.connect(args.db_path, timeout=30.0, isolation_level=None)
    try:
        total_rows = con.execute("SELECT count(*) FROM readings").fetchone()[0]
        counts = clean(con, dry_run=args.dry_run)
        logger.info("%s (%d rows in total):",
                    "Would null" if args.dry_run else "Nulled", total_rows)
        for field, count in counts.items():
            logger.info("  %-16s %6d", field, count)
        if not args.dry_run and not args.no_vacuum and any(counts.values()):
            con.execute("VACUUM")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
