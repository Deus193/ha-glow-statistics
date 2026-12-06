"""Bounded, durable discovery of missing historical meter intervals."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
import sqlite3

HOUR = 3600
SLOT = 1800
DAY = 86400


@dataclass(frozen=True)
class GapScan:
    start: int
    end: int
    next_cursor: int
    missing_hours: int
    queued_windows: int


def gap_ranges(start: int, end: int, present: set[int], covered: list[tuple[int, int]]) -> tuple[int, list[tuple[int, int]]]:
    """Detect absent half-hours, without treating recorded zero values as missing."""
    if start % HOUR or end % HOUR or end < start:
        raise ValueError("Expected aligned UTC hour boundaries")
    missing = 0
    ranges: list[tuple[int, int]] = []
    for hour in range(start, end, HOUR):
        if hour in present and hour + SLOT in present:
            continue
        missing += 1
        # Leave overlapping existing recovery windows alone, including their backoff.
        if any(a < hour + HOUR and b > hour for a, b in covered):
            continue
        if ranges and ranges[-1][1] == hour and hour + HOUR - ranges[-1][0] <= DAY:
            ranges[-1] = (ranges[-1][0], hour + HOUR)
        else:
            ranges.append((hour, hour + HOUR))
    return missing, ranges


def _schema(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS gap_scan (resource TEXT PRIMARY KEY, start INTEGER NOT NULL, end INTEGER NOT NULL, next_cursor INTEGER NOT NULL, missing_hours INTEGER NOT NULL, queued_windows INTEGER NOT NULL)")


def scan_gaps(path: str | Path, resource: str, now: int, days: int = 14) -> GapScan | None:
    """Scan a bounded slice inside known meter coverage; enqueue and checkpoint atomically."""
    if not 1 <= days <= 31:
        raise ValueError("Scan slice must be 1 to 31 days")
    db = sqlite3.connect(path, timeout=15)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            _schema(db)
            first, last = db.execute("SELECT MIN(slot),MAX(slot) FROM readings WHERE resource=?", (resource,)).fetchone()
            if first is None or last is None:
                return None
            lower = ((first + HOUR - 1) // HOUR) * HOUR
            upper = min((last + SLOT) // HOUR * HOUR, now // HOUR * HOUR)
            if upper <= lower:
                return None
            previous = db.execute("SELECT next_cursor FROM gap_scan WHERE resource=?", (resource,)).fetchone()
            start = previous[0] if previous and lower <= previous[0] < upper else lower
            end = min(start + days * DAY, upper)
            present = {row[0] for row in db.execute("SELECT slot FROM readings WHERE resource=? AND slot>=? AND slot<?", (resource, start, end))}
            covered = list(db.execute("SELECT start,end FROM pending WHERE resource=? AND start<? AND end>?", (resource, end, start)))
            missing, ranges = gap_ranges(start, end, present, covered)
            for a, b in ranges:
                db.execute("INSERT OR IGNORE INTO pending VALUES (?,?,?,?,?)", (resource, a, b, 0, now))
            result = GapScan(start, end, end if end < upper else lower, missing, len(ranges))
            db.execute("INSERT INTO gap_scan VALUES (?,?,?,?,?,?) ON CONFLICT(resource) DO UPDATE SET start=excluded.start,end=excluded.end,next_cursor=excluded.next_cursor,missing_hours=excluded.missing_hours,queued_windows=excluded.queued_windows", (resource, result.start, result.end, result.next_cursor, result.missing_hours, result.queued_windows))
            return result
    finally:
        db.close()


def gap_status(path: str | Path, resource: str) -> dict | None:
    """Read the last scan summary without exposing meter identity or individual readings."""
    db = sqlite3.connect(path, timeout=15)
    try:
        _schema(db)
        row = db.execute("SELECT start,end,next_cursor,missing_hours,queued_windows FROM gap_scan WHERE resource=?", (resource,)).fetchone()
        return asdict(GapScan(*row)) if row else None
    finally:
        db.close()
