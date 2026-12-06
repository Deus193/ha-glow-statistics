import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

# Load the standalone helper without importing Home Assistant integration setup.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "glow_statistics"))
from reliability import ReadingCache, complete_hours, adaptive_fetch, publication_matches

UTC=timezone.utc
START=datetime(2026,12,1,tzinfo=UTC)
DAY=timedelta(days=1)
SLOT=timedelta(minutes=30)
class ServerError(Exception): pass
class RateLimit(Exception): pass

class CacheTests(unittest.TestCase):
    def test_cache_survives_reopen_and_keeps_missing_slots(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'cache.sqlite3'
            ReadingCache(path).save('electricity',{START:0.4, START+SLOT:0.6})
            cache=ReadingCache(path)
            cache.save('electricity',{START:0.5})
            self.assertEqual(cache.read('electricity',START,START+2*SLOT),{START:0.5,START+SLOT:0.6})
            self.assertEqual(complete_hours(cache.read('electricity',START,START+2*SLOT)),{START:1.1})
            self.assertTrue(cache.complete('electricity',START,START+2*SLOT))
            self.assertFalse(cache.complete('gas',START,START+2*SLOT))
            self.assertFalse(cache.complete('electricity',START,START+3*SLOT))
    def test_incomplete_hour_not_emitted(self):
        self.assertEqual(complete_hours({START:0.4}),{})
    def test_zero_is_valid_and_resources_are_separate(self):
        with tempfile.TemporaryDirectory() as d:
            c=ReadingCache(Path(d)/'cache.sqlite3')
            c.save('gas',{START:0.0, START+SLOT:0.0})
            c.save('electricity',{START:1.0})
            self.assertEqual(complete_hours(c.read('gas',START,START+DAY)),{START:0.0})
            self.assertEqual(c.read('electricity',START,START+DAY),{START:1.0})
    def test_invalid_samples_not_persisted(self):
        with tempfile.TemporaryDirectory() as d:
            c=ReadingCache(Path(d)/'cache.sqlite3')
            c.save('gas',{START:float('nan'), START+SLOT:float('inf'),START+timedelta(minutes=1):3})
            self.assertEqual(c.read('gas',START,START+DAY),{})

class AdaptiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_error_splits_and_persists(self):
        calls=[]; saved={}
        async def fetch(a,b):
            calls.append((a,b))
            if b-a>DAY: raise ServerError()
            return {a:1.0}
        async def persist(x): saved.update(x)
        result=await adaptive_fetch(START,START+4*DAY,fetch,persist,lambda e:isinstance(e,ServerError),pause=0)
        self.assertEqual(len(calls),7)
        self.assertEqual(result,saved)
        self.assertEqual(len(saved),4)
    async def test_success_persists_before_later_failure(self):
        saved={}
        async def fetch(a,b):
            if b-a>DAY or a>START: raise ServerError()
            return {a:1.0}
        async def persist(x): saved.update(x)
        with self.assertRaises(ServerError):
            await adaptive_fetch(START,START+2*DAY,fetch,persist,lambda e:isinstance(e,ServerError),pause=0)
        self.assertEqual(saved,{START:1.0})
    async def test_rate_limit_does_not_split(self):
        calls=[]
        async def fetch(a,b): calls.append((a,b)); raise RateLimit()
        async def persist(x): self.fail('unexpected persist')
        with self.assertRaises(RateLimit):
            await adaptive_fetch(START,START+10*DAY,fetch,persist,lambda e:isinstance(e,ServerError),pause=0)
        self.assertEqual(len(calls),1)
    async def test_minimum_range_failure_propagates(self):
        calls=[]
        async def fetch(a,b): calls.append((a,b)); raise ServerError()
        async def persist(x): self.fail('unexpected persist')
        with self.assertRaises(ServerError):
            await adaptive_fetch(START,START+DAY,fetch,persist,lambda e:isinstance(e,ServerError),pause=0)
        self.assertEqual(len(calls),1)

class PendingWindowTests(unittest.TestCase):
    def test_deferred_window_survives_restart_and_is_meter_specific(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "cache.sqlite3"
            ReadingCache(path).defer("electricity", START, START + DAY, START)
            cache = ReadingCache(path)
            self.assertEqual(cache.pending_count("electricity"), 1)
            self.assertEqual(cache.due("electricity", START), [])
            self.assertEqual(cache.due("gas", START + DAY), [])
            due = cache.due("electricity", START + timedelta(minutes=15))
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0].attempts, 1)
            self.assertEqual(due[0].start, START)
            cache.defer("electricity", START, START + DAY, START + DAY)
            self.assertEqual(cache.due("electricity", START + DAY + timedelta(minutes=15)), [])
            self.assertEqual(cache.due("electricity", START + DAY + timedelta(minutes=30))[0].attempts, 2)
            cache.resolve("electricity", START, START + DAY)
            self.assertEqual(cache.pending_count("electricity"), 0)

    def test_resolution_does_not_remove_uncovered_ranges(self):
        with tempfile.TemporaryDirectory() as d:
            cache = ReadingCache(Path(d) / "cache.sqlite3")
            cache.defer("gas", START, START + DAY, START)
            cache.defer("gas", START + DAY, START + 2 * DAY, START)
            cache.resolve("gas", START, START + DAY)
            self.assertEqual(cache.pending_count("gas"), 1)
            self.assertEqual(cache.due("gas", START + DAY)[0].start, START + DAY)


class DurableJobTests(unittest.TestCase):
    def test_checkpoint_reopens_and_keeps_original_bounds(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "cache.sqlite3"
            cache = ReadingCache(path)
            job = cache.start_backfill("gas", START, START + 3 * DAY)
            cache.save("gas", {START + 2 * DAY: 1.0})
            cache.advance_backfill("gas", job.cursor, START + 2 * DAY, 0, True, False)
            cache = ReadingCache(path)
            resumed = cache.start_backfill("gas", START + DAY, START + 4 * DAY)
            self.assertEqual(resumed.start, START)
            self.assertEqual(resumed.end, START + 3 * DAY)
            self.assertEqual(resumed.cursor, START + 2 * DAY)
            self.assertTrue(resumed.seen)
            self.assertIsNone(cache.backfill_job("electricity"))
            with self.assertRaises(RuntimeError):
                cache.advance_backfill("gas", job.cursor, START + DAY, 0, True, False)

    def test_journal_survives_restart_and_acknowledges_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "cache.sqlite3"
            cache = ReadingCache(path)
            cache.start_backfill("gas", START, START + DAY)
            cache.advance_backfill("gas", START + DAY, START, 0, True, True)
            cache.defer("gas", START, START + DAY, START)
            cache.defer("gas", START + DAY, START + 2 * DAY, START)
            a, b = int(START.timestamp()), int((START + DAY).timestamp())
            payload = {"energy": [[a, 2.5]], "cost": [[a, 0.5]], "resolved": [[a, b]], "backfill": True}
            cache.stage_publication("gas", payload)
            cache = ReadingCache(path)
            self.assertEqual(cache.publication("gas"), payload)
            self.assertEqual(cache.pending_count("gas"), 2)
            self.assertIsNotNone(cache.backfill_job("gas"))
            with self.assertRaises(RuntimeError):
                cache.acknowledge_publication("gas", {**payload, "cost": []})
            cache.acknowledge_publication("gas", payload)
            self.assertIsNone(cache.publication("gas"))
            self.assertIsNone(cache.backfill_job("gas"))
            self.assertEqual(cache.pending_count("gas"), 1)

    def test_readback_checks_every_expected_row(self):
        expected = [[1, 0.25], [2, 1.0], [3, 2.0]]
        self.assertTrue(publication_matches(expected, {1: 0.25, 2: 1.00001, 3: 2.0}, 3))
        self.assertFalse(publication_matches(expected, {1: 0.25, 3: 2.0}, 3))
        self.assertFalse(publication_matches(expected, {1: 0.25, 2: 1.1, 3: 2.0}, 3))
        self.assertFalse(publication_matches(expected, {1: 0.25, 2: float("nan"), 3: 2.0}, 3))


if __name__ == "__main__":
    unittest.main()
