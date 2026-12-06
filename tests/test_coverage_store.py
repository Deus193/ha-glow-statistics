import sqlite3
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "glow_statistics"))
from historical_coverage import CoverageStore, HOUR, WINDOW, REVISIT, finish_work


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "cache.db"
        self.store = CoverageStore(self.path)

    def test_full_sweep_without_readings_and_restart(self):
        work = self.store.next_sweep("gas", 0, 2 * WINDOW + HOUR, 100)
        self.assertEqual((work.start, work.end), (WINDOW + HOUR, 2 * WINDOW + HOUR))
        self.store.finish("gas", work, 0, 100)
        self.store = CoverageStore(self.path)
        work = self.store.next_sweep("gas", 0, 2 * WINDOW + HOUR, 101)
        self.assertEqual((work.start, work.end), (HOUR, WINDOW + HOUR))
        self.store.finish("gas", work, 3, 101)
        work = self.store.next_sweep("gas", 0, 2 * WINDOW + HOUR, 102)
        self.assertEqual((work.start, work.end), (0, HOUR))
        self.store.finish("gas", work, 0, 102)
        self.assertIsNone(self.store.next_sweep("gas", 0, 2 * WINDOW + HOUR, 103))
        self.assertIsNotNone(self.store.next_sweep("gas", 0, 3 * WINDOW, 102 + REVISIT))
        self.assertEqual(self.store.status("gas")["empty_windows"], 2)

    def test_manual_queue_all_meters_and_fixed_bounds(self):
        self.store.enqueue(["gas", "electricity"], 0, WINDOW + HOUR, 100)
        self.store.enqueue(["gas", "electricity"], 0, WINDOW + HOUR, 100)
        self.assertEqual(self.store.status("gas")["manual_windows"], 2)
        first = self.store.next_manual("gas", 100)
        self.store.finish("gas", first, 0, 100)
        self.assertEqual(self.store.next_manual("gas", 100).start, WINDOW)
        self.assertEqual(self.store.next_manual("electricity", 100), first)

    def test_failure_and_retry_do_not_advance_cursor(self):
        work = self.store.next_sweep("gas", 0, WINDOW, 100)
        self.store.postpone("gas", work, 100)
        self.assertIsNone(self.store.next_sweep("gas", 0, WINDOW, 101))
        self.assertEqual(self.store.next_sweep("gas", 0, WINDOW, 3700), work)
        self.assertEqual(self.store.status("gas")["sweep"]["cursor"], WINDOW)

    def test_failed_window_recorded_and_sweep_can_continue(self):
        work = self.store.next_sweep("gas", 0, 2 * WINDOW, 100)
        self.store.finish("gas", work, -1, 100)
        self.assertEqual(self.store.next_sweep("gas", 0, 2 * WINDOW, 101).end, WINDOW)
        self.assertEqual(self.store.status("gas")["failed_windows"], 1)

    def test_checkpoint_transaction_rolls_back(self):
        self.store.enqueue(["gas"], 0, HOUR, 100)
        work = self.store.next_manual("gas", 100)
        with self.assertRaises(RuntimeError):
            with sqlite3.connect(self.path) as db:
                finish_work(db, "gas", work, 1, 100)
                raise RuntimeError("publication not confirmed")
        self.assertEqual(self.store.next_manual("gas", 100), work)
        self.assertEqual(self.store.status("gas")["observed_windows"], 0)


if __name__ == "__main__":
    unittest.main()
