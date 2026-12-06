"""Standalone gap recovery tests; no Home Assistant dependency."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "glow_statistics"))
from gaps import DAY, HOUR, SLOT, gap_ranges, gap_status, scan_gaps


class GapTests(unittest.TestCase):
    def test_partial_hour_and_zero_sample(self):
        self.assertEqual(gap_ranges(0, 3 * HOUR, {0, SLOT, HOUR, 2 * HOUR, 2 * HOUR + SLOT}, []), (1, [(HOUR, 2 * HOUR)]))

    def test_overlap_and_chunk_limit(self):
        count, ranges = gap_ranges(0, 3 * DAY, set(), [(DAY, DAY + HOUR)])
        self.assertEqual(count, 72)
        self.assertEqual(ranges, [(0, DAY), (DAY + HOUR, 2 * DAY + HOUR), (2 * DAY + HOUR, 3 * DAY)])

    def test_scan_persists_cursor_and_preserves_existing_backoff(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "cache.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE readings (resource TEXT,slot INTEGER,value REAL,PRIMARY KEY(resource,slot))")
                db.execute("CREATE TABLE pending (resource TEXT,start INTEGER,end INTEGER,attempts INTEGER,due INTEGER,PRIMARY KEY(resource,start,end))")
                db.executemany("INSERT INTO readings VALUES (?,?,?)", [("gas", 0, 0.0), ("gas", SLOT, 0.0), ("gas", 2 * DAY, 0.0), ("gas", 2 * DAY + SLOT, 0.0), ("electricity", HOUR, 0.0)])
                db.execute("INSERT INTO pending VALUES (?,?,?,?,?)", ("gas", HOUR, 2 * HOUR, 3, 9 * DAY))
            first = scan_gaps(path, "gas", 4 * DAY, days=1)
            self.assertEqual(first.next_cursor, DAY)
            self.assertEqual(first.missing_hours, 23)
            self.assertEqual(first.queued_windows, 1)
            self.assertEqual(gap_status(path, "gas")["next_cursor"], DAY)
            second = scan_gaps(path, "gas", 4 * DAY, days=1)
            self.assertEqual(second.start, DAY)
            self.assertEqual(second.missing_hours, 24)
            third = scan_gaps(path, "gas", 4 * DAY, days=1)
            self.assertEqual(third.next_cursor, 0)
            self.assertEqual(third.missing_hours, 0)
            repeat = scan_gaps(path, "gas", 4 * DAY, days=1)
            self.assertEqual(repeat.queued_windows, 0)
            self.assertIsNone(scan_gaps(path, "electricity", 4 * DAY))
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT attempts,due FROM pending WHERE resource='gas' AND start=?", (HOUR,)).fetchone(), (3, 9 * DAY))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM pending WHERE resource='electricity'").fetchone()[0], 0)

    def test_no_invention_outside_observed_extent(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "cache.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE readings (resource TEXT,slot INTEGER,value REAL,PRIMARY KEY(resource,slot))")
                db.execute("CREATE TABLE pending (resource TEXT,start INTEGER,end INTEGER,attempts INTEGER,due INTEGER,PRIMARY KEY(resource,start,end))")
                db.executemany("INSERT INTO readings VALUES (?,?,?)", [("gas", SLOT, 1), ("gas", HOUR, 1), ("gas", HOUR + SLOT, 0), ("gas", 2 * HOUR, 0)])
            result = scan_gaps(path, "gas", 7 * DAY)
            self.assertEqual((result.start, result.end, result.missing_hours), (HOUR, 2 * HOUR, 0))


if __name__ == "__main__":
    unittest.main()
