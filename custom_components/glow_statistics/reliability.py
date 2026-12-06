"""Durable half-hour reading cache and bounded adaptive requests (stdlib only)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
from typing import Awaitable, Callable

if __package__:
    from .historical_coverage import Work, finish_work
else:  # Standalone regression test entry point.
    from historical_coverage import Work, finish_work

UTC = timezone.utc
SLOT = timedelta(minutes=30)
MIN_WINDOW = timedelta(days=1)


def _epoch(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("Timezone-aware dates required")
    return int(value.timestamp())


@dataclass(frozen=True, slots=True)
class PendingWindow:
    start: datetime
    end: datetime
    attempts: int
    due: datetime


@dataclass(frozen=True, slots=True)
class BackfillJob:
    start: datetime
    end: datetime
    cursor: datetime
    empty: int = 0
    seen: bool = False
    scanned: bool = False

    @property
    def scanned_seconds(self) -> int:
        return int((self.end - self.cursor).total_seconds())


class ReadingCache:
    """One SQLite file per config entry; every operation owns its connection."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=15)
        db.execute("CREATE TABLE IF NOT EXISTS readings (resource TEXT NOT NULL, slot INTEGER NOT NULL, value REAL NOT NULL, PRIMARY KEY(resource, slot))")
        db.execute(
            "CREATE TABLE IF NOT EXISTS pending (resource TEXT NOT NULL, start INTEGER NOT NULL, "
            "end INTEGER NOT NULL, attempts INTEGER NOT NULL, due INTEGER NOT NULL, "
            "PRIMARY KEY(resource,start,end))"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS backfill (resource TEXT PRIMARY KEY, "
            "start INTEGER NOT NULL, end INTEGER NOT NULL, cursor INTEGER NOT NULL, "
            "empty INTEGER NOT NULL, seen INTEGER NOT NULL, scanned INTEGER NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS publication (resource TEXT PRIMARY KEY, payload TEXT NOT NULL)"
        )
        return db

    def backfill_job(self, resource: str) -> BackfillJob | None:
        db = self._connect()
        try:
            row = db.execute(
                "SELECT start,end,cursor,empty,seen,scanned FROM backfill WHERE resource=?",
                (resource,),
            ).fetchone()
            if row is None:
                return None
            a, b, cursor, empty, seen, scanned = row
            return BackfillJob(datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC),
                               datetime.fromtimestamp(cursor, UTC), empty, bool(seen), bool(scanned))
        finally:
            db.close()

    def start_backfill(self, resource: str, start: datetime, end: datetime) -> BackfillJob:
        if start >= end:
            raise ValueError("Backfill range must be nonempty")
        db = self._connect()
        try:
            with db:
                db.execute("INSERT OR IGNORE INTO backfill VALUES (?,?,?,?,?,?,?)",
                           (resource, _epoch(start), _epoch(end), _epoch(end), 0, 0, 0))
        finally:
            db.close()
        job = self.backfill_job(resource)
        assert job is not None
        return job

    def advance_backfill(self, resource: str, previous: datetime, cursor: datetime,
                         empty: int, seen: bool, scanned: bool) -> None:
        """Checkpoint only after the associated readings have been committed."""
        db = self._connect()
        try:
            with db:
                changed = db.execute(
                    "UPDATE backfill SET cursor=?,empty=?,seen=?,scanned=? "
                    "WHERE resource=? AND cursor=? AND scanned=0 AND start<=? AND cursor>?",
                    (_epoch(cursor), empty, int(seen), int(scanned), resource,
                     _epoch(previous), _epoch(cursor), _epoch(cursor)),
                ).rowcount
                if changed != 1:
                    raise RuntimeError("Backfill checkpoint conflict")
        finally:
            db.close()

    def finish_backfill(self, resource: str) -> None:
        db = self._connect()
        try:
            with db:
                db.execute("DELETE FROM backfill WHERE resource=? AND scanned=1", (resource,))
        finally:
            db.close()

    def stage_publication(self, resource: str, payload: dict) -> None:
        """Durably save exact recorder rows before submission; never overwrite unacknowledged work."""
        db = self._connect()
        try:
            with db:
                db.execute("INSERT INTO publication VALUES (?,?)",
                           (resource, json.dumps(payload, allow_nan=False, separators=(",", ":"))))
        finally:
            db.close()

    def publication(self, resource: str) -> dict | None:
        db = self._connect()
        try:
            row = db.execute("SELECT payload FROM publication WHERE resource=?", (resource,)).fetchone()
            return json.loads(row[0]) if row else None
        finally:
            db.close()

    def acknowledge_publication(self, resource: str, payload: dict) -> None:
        """Atomically clear a verified journal and its fully covered pending windows."""
        db = self._connect()
        try:
            with db:
                row = db.execute("SELECT payload FROM publication WHERE resource=?", (resource,)).fetchone()
                if row is None or json.loads(row[0]) != payload:
                    raise RuntimeError("Publication journal changed")
                for a, b in payload.get("resolved", []):
                    db.execute("DELETE FROM pending WHERE resource=? AND start>=? AND end<=?",
                               (resource, a, b))
                if payload.get("backfill"):
                    db.execute("DELETE FROM backfill WHERE resource=? AND scanned=1", (resource,))
                if coverage := payload.get("coverage"):
                    finish_work(db, resource, Work(**coverage["work"]),
                                coverage["complete_hours"], coverage["checked"])
                db.execute("DELETE FROM publication WHERE resource=?", (resource,))
        finally:
            db.close()

    def defer(self, resource: str, start: datetime, end: datetime, now: datetime) -> None:
        """Remember a failed range durably, with capped exponential backoff."""
        a, b, current = _epoch(start), _epoch(end), _epoch(now)
        if b <= a:
            return
        db = self._connect()
        try:
            with db:
                row = db.execute(
                    "SELECT attempts FROM pending WHERE resource=? AND start=? AND end=?",
                    (resource, a, b),
                ).fetchone()
                attempts = (row[0] if row else 0) + 1
                delay = min(86400, 900 * 2 ** min(attempts - 1, 7))
                db.execute(
                    "INSERT INTO pending VALUES (?,?,?,?,?) ON CONFLICT(resource,start,end) "
                    "DO UPDATE SET attempts=excluded.attempts,due=excluded.due",
                    (resource, a, b, attempts, current + delay),
                )
        finally:
            db.close()

    def due(self, resource: str, now: datetime, limit: int = 2) -> list[PendingWindow]:
        db = self._connect()
        try:
            return [
                PendingWindow(datetime.fromtimestamp(a, UTC), datetime.fromtimestamp(b, UTC),
                              attempts, datetime.fromtimestamp(due, UTC))
                for a, b, attempts, due in db.execute(
                    "SELECT start,end,attempts,due FROM pending WHERE resource=? AND due<=? "
                    "ORDER BY due,start LIMIT ?", (resource, _epoch(now), limit)
                )
            ]
        finally:
            db.close()

    def resolve(self, resource: str, start: datetime, end: datetime) -> None:
        """Clear queued ranges fully covered by a successful request."""
        db = self._connect()
        try:
            with db:
                db.execute("DELETE FROM pending WHERE resource=? AND start>=? AND end<=?",
                           (resource, _epoch(start), _epoch(end)))
        finally:
            db.close()

    def pending_count(self, resource: str) -> int:
        db = self._connect()
        try:
            return db.execute("SELECT COUNT(*) FROM pending WHERE resource=?", (resource,)).fetchone()[0]
        finally:
            db.close()

    def save(self, resource: str, slots: dict[datetime, float]) -> None:
        rows = [(resource, _epoch(t), float(v)) for t, v in slots.items()
                if v is not None and math.isfinite(float(v)) and _epoch(t) % 1800 == 0]
        db = self._connect()
        try:
            with db:
                db.executemany("INSERT INTO readings VALUES (?, ?, ?) ON CONFLICT(resource,slot) DO UPDATE SET value=excluded.value", rows)
        finally:
            db.close()

    def read(self, resource: str, start: datetime, end: datetime) -> dict[datetime, float]:
        db = self._connect()
        try:
            return {datetime.fromtimestamp(t, UTC): v for t, v in db.execute(
                "SELECT slot,value FROM readings WHERE resource=? AND slot>=? AND slot<? ORDER BY slot",
                (resource, _epoch(start), _epoch(end)))}
        finally:
            db.close()

    def complete(self, resource: str, start: datetime, end: datetime) -> bool:
        """Only skip a backfill range if every aligned slot is already cached."""
        a, b = _epoch(start), _epoch(end)
        if a % 1800 or b % 1800 or b <= a:
            return False
        db = self._connect()
        try:
            n = db.execute("SELECT COUNT(*) FROM readings WHERE resource=? AND slot>=? AND slot<?", (resource, a, b)).fetchone()[0]
            return n == (b-a)//1800
        finally:
            db.close()


def publication_matches(expected: list[list], observed: dict[int, float], digits: int) -> bool:
    """Compare every expected timestamp and rounded sum, not merely the final row."""
    tolerance = 0.5 * 10 ** -digits + 1e-10
    return all(ts in observed and math.isfinite(observed[ts]) and abs(observed[ts] - value) <= tolerance
               for ts, value in expected)


def complete_hours(slots: dict[datetime, float]) -> dict[datetime, float]:
    """Never replace a complete hour with a partial hour."""
    out = {}
    for t, value in slots.items():
        if t.minute == 0 and t.second == 0 and t.microsecond == 0 and t + SLOT in slots:
            out[t] = max(value, 0.0) + max(slots[t+SLOT], 0.0)
    return out


async def adaptive_fetch(start: datetime, end: datetime, fetch: Callable,
                         persist: Callable[..., Awaitable[None]],
                         splittable: Callable[[Exception], bool], pause: float = 1.0):
    """Half-open ranges; split only server errors, persist each successful leaf.

    A minimum-size failure raises rather than inventing missing consumption.
    Authentication and rate limits must not trigger subdivision.
    """
    if start >= end:
        return {}
    try:
        readings = await fetch(start, end)
    except Exception as exc:
        if not splittable(exc) or end-start <= MIN_WINDOW:
            raise
        # Split at a half-hour boundary, with neither side empty.
        mid = start + (end-start)/2
        mid = datetime.fromtimestamp((_epoch(mid)//1800)*1800, UTC)
        if not start < mid < end:
            raise
        if pause:
            await asyncio.sleep(pause)
        left = await adaptive_fetch(start, mid, fetch, persist, splittable, pause)
        if pause:
            await asyncio.sleep(pause)
        right = await adaptive_fetch(mid, end, fetch, persist, splittable, pause)
        return left | right
    await persist(readings)
    return readings
