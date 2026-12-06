"""Persistent historical coverage and manual-import windows (UTC epoch seconds)."""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3

HOUR = 3600
WINDOW = 10 * 86400
REVISIT = 30 * 86400


@dataclass(frozen=True)
class Work:
    kind: str
    start: int
    end: int


def schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS coverage_sweep (resource TEXT PRIMARY KEY, lower INTEGER NOT NULL, upper INTEGER NOT NULL, cursor INTEGER NOT NULL, next_due INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS manual_windows (resource TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, due INTEGER NOT NULL, PRIMARY KEY(resource,start,end))")
    db.execute("CREATE TABLE IF NOT EXISTS coverage_observations (resource TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, complete_hours INTEGER NOT NULL, checked INTEGER NOT NULL, PRIMARY KEY(resource,start,end))")


class CoverageStore:
    def __init__(self, path):
        self.path = path

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        schema(db)
        return db

    def enqueue(self, resources, start, end, now):
        if start % HOUR or end % HOUR or start >= end:
            raise ValueError("Expected a nonempty range of complete UTC hours")
        db = self._connect()
        try:
            with db:
                for resource in resources:
                    for a in range(start, end, WINDOW):
                        db.execute("INSERT OR IGNORE INTO manual_windows VALUES (?,?,?,?)", (resource, a, min(a + WINDOW, end), now))
        finally:
            db.close()

    def next_manual(self, resource, now):
        db = self._connect()
        try:
            row = db.execute("SELECT start,end FROM manual_windows WHERE resource=? AND due<=? ORDER BY due,start LIMIT 1", (resource, now)).fetchone()
            return Work("manual", *row) if row else None
        finally:
            db.close()

    def postpone(self, resource, work, now):
        db = self._connect()
        try:
            with db:
                if work.kind == "manual":
                    db.execute("UPDATE manual_windows SET due=? WHERE resource=? AND start=? AND end=?", (now + 3600, resource, work.start, work.end))
                else:
                    db.execute("UPDATE coverage_sweep SET next_due=? WHERE resource=? AND cursor=?", (now + 3600, resource, work.end))
        finally:
            db.close()

    def next_sweep(self, resource, lower, upper, now):
        if lower % HOUR or upper % HOUR or lower >= upper:
            return None
        db = self._connect()
        try:
            with db:
                row = db.execute("SELECT lower,upper,cursor,next_due FROM coverage_sweep WHERE resource=?", (resource,)).fetchone()
                if row is None or lower < row[0] or (row[2] <= row[0] and now >= row[3]):
                    db.execute("INSERT INTO coverage_sweep VALUES (?,?,?,?,?) ON CONFLICT(resource) DO UPDATE SET lower=excluded.lower,upper=excluded.upper,cursor=excluded.cursor,next_due=excluded.next_due", (resource, lower, upper, upper, now))
                    row = (lower, upper, upper, now)
                lo, hi, cursor, due = row
                if cursor <= lo or now < due:
                    return None
                return Work("sweep", max(lo, cursor - WINDOW), cursor)
        finally:
            db.close()

    def finish(self, resource, work, complete_hours, now):
        db = self._connect()
        try:
            with db:
                finish_work(db, resource, work, complete_hours, now)
        finally:
            db.close()

    def status(self, resource):
        db = self._connect()
        try:
            row = db.execute("SELECT lower,upper,cursor,next_due FROM coverage_sweep WHERE resource=?", (resource,)).fetchone()
            count = db.execute("SELECT COUNT(*) FROM manual_windows WHERE resource=?", (resource,)).fetchone()[0]
            observations = db.execute("SELECT COUNT(*),COALESCE(SUM(CASE WHEN complete_hours=0 THEN 1 ELSE 0 END),0),COALESCE(SUM(CASE WHEN complete_hours<0 THEN 1 ELSE 0 END),0) FROM coverage_observations WHERE resource=?", (resource,)).fetchone()
            return {"sweep": dict(zip(("lower", "upper", "cursor", "next_due"), row)) if row else None, "manual_windows": count, "observed_windows": observations[0], "empty_windows": observations[1], "failed_windows": observations[2]}
        finally:
            db.close()


def finish_work(db, resource, work, complete_hours, now):
    """Called in the same transaction as publication acknowledgement, if rows exist."""
    schema(db)
    if not -1 <= complete_hours <= (work.end - work.start) // HOUR:
        raise ValueError("Invalid coverage count")
    if work.kind == "manual":
        changed = db.execute("DELETE FROM manual_windows WHERE resource=? AND start=? AND end=?", (resource, work.start, work.end)).rowcount
    elif work.kind == "sweep":
        changed = db.execute("UPDATE coverage_sweep SET cursor=?,next_due=CASE WHEN lower=? THEN ? ELSE ? END WHERE resource=? AND cursor=?", (work.start, work.start, now + REVISIT, now, resource, work.end)).rowcount
    else:
        raise ValueError("Unknown job kind")
    if changed != 1:
        raise RuntimeError("Coverage checkpoint conflict")
    db.execute("INSERT INTO coverage_observations VALUES (?,?,?,?,?) ON CONFLICT(resource,start,end) DO UPDATE SET complete_hours=excluded.complete_hours,checked=excluded.checked", (resource, work.start, work.end, complete_hours, now))
