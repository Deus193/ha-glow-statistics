"""A short, plain-English log of what the integration did, shown on the Glow Statistics page.

Each line is something a person would want to know: readings arrived, Glow could not be
reached, a meter went quiet, the permission to read a meter runs out soon. A line that repeats
the one before it only counts up ("18 times, last 18:33"), so an hourly "nothing new" stays one
line. The log is kept in Home Assistant's storage, so it survives a restart.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, TARIFF_TZ

STORE_VERSION = 1
MAX_ENTRIES = 200
SAVE_DELAY = 30  # seconds: a burst of lines is written once
INFO = "info"
WARNING = "warning"
ERROR = "error"
LEVELS = (INFO, WARNING, ERROR)


def uk_time(when: datetime, now: datetime | None = None) -> str:
    """A reading time as people in the UK say it, such as "13:00 on 4 Dec" (year if not this one)."""
    local = when.astimezone(TARIFF_TZ)
    this_year = (now or dt_util.utcnow()).astimezone(TARIFF_TZ).year
    day = f"{local.day} {local:%b}" + (f" {local.year}" if local.year != this_year else "")
    return f"{local:%H:%M} on {day}"


def uk_date(when: datetime) -> str:
    """A UK date such as "4 Dec 2026"."""
    local = when.astimezone(TARIFF_TZ)
    return f"{local.day} {local:%b %Y}"


@dataclass(slots=True)
class Activity:
    """One line of the log."""

    when: datetime  # first time it happened
    level: str
    message: str
    count: int = 1
    last: datetime | None = None  # latest repeat, when count > 1

    def as_dict(self) -> dict[str, Any]:
        """For storage and the page."""
        return {
            "when": self.when.isoformat(),
            "level": self.level,
            "message": self.message,
            "count": self.count,
            "last": self.last.isoformat() if self.last else None,
        }


class ActivityLog:
    """The log of one config entry, oldest first in memory."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[list[dict[str, Any]]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry_id}.activity")
        self._lines: deque[Activity] = deque(maxlen=MAX_ENTRIES)

    async def async_load(self) -> None:
        """Read the saved log; lines that cannot be read are skipped."""
        for item in await self._store.async_load() or []:
            if not isinstance(item, dict) or not isinstance(item.get("message"), str):
                continue
            when = dt_util.parse_datetime(str(item.get("when") or ""))
            if when is None:
                continue
            level = item.get("level") if item.get("level") in LEVELS else INFO
            try:
                count = max(int(item.get("count") or 1), 1)
            except (TypeError, ValueError):
                count = 1
            self._lines.append(
                Activity(
                    when=when,
                    level=level,
                    message=item["message"],
                    count=count,
                    last=dt_util.parse_datetime(str(item.get("last") or "")),
                )
            )

    @callback
    def add(self, level: str, message: str, when: datetime | None = None) -> None:
        """Add a line; a repeat of the newest line only counts up."""
        now = when or dt_util.utcnow()
        newest = self._lines[-1] if self._lines else None
        if newest is not None and newest.message == message and newest.level == level:
            newest.count += 1
            newest.last = now
        else:
            self._lines.append(Activity(when=now, level=level, message=message))
        self._store.async_delay_save(self._data, SAVE_DELAY)

    def _data(self) -> list[dict[str, Any]]:
        return [line.as_dict() for line in self._lines]

    def newest_first(self) -> list[dict[str, Any]]:
        """The log for the page."""
        return [line.as_dict() for line in reversed(self._lines)]

    async def async_flush(self) -> None:
        """Write the log now (before a reload, which would drop a pending delayed save)."""
        await self._store.async_save(self._data())

    async def async_remove(self) -> None:
        """Delete the saved log (the integration was removed)."""
        await self._store.async_remove()
