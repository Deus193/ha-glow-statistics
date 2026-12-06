"""Durable half-hour reading cache and bounded adaptive requests (stdlib only)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import sqlite3
from typing import Awaitable, Callable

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
        return db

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
