"""Coordinator: fetch Glow readings and rewrite the hourly external statistics."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .activity import ERROR, INFO, WARNING, ActivityLog, uk_date, uk_time
from .api import GlowAuthError, GlowClient, GlowConnectionError, GlowConsent, GlowError, GlowResource
from .const import (
    BACKFILL_EMPTY_WINDOWS,
    CONF_BACKFILL_DAYS,
    CONF_LOOKBACK_DAYS,
    CONF_OVERRIDES,
    CONF_SCAN_INTERVAL,
    DEFAULT_BACKFILL_DAYS,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FUELS,
    MAX_PT30M_SPAN,
    REQUEST_PAUSE,
    TARIFF_TZ,
    Fuel,
)
from .octopus import OctopusClient, OctopusError
from .statistics import (
    EPOCH,
    HOUR,
    async_last_stat,
    async_window,
    build_rows,
    cost_metadata,
    energy_metadata,
    floor_hour,
    hourly_costs,
    hourly_from_slots,
)
from .tariffs import (
    OV_FUEL,
    Prices,
    TariffResolver,
    fingerprint,
    note_tariff_seen,
    overrides_for,
    record_api_tariff,
)

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1
HALF_HOUR = timedelta(minutes=30)
# A meter this long without a new reading is reported as quiet.
QUIET_AFTER = timedelta(hours=24)
# How often to ask Glow until when it may read each meter, and how early to warn.
CONSENT_CHECK_EVERY = timedelta(days=1)
CONSENT_WARN_BEFORE = timedelta(days=30)
CONSENT_FUELS = {"mpan": "electricity", "mprn": "gas"}

type GlowConfigEntry = ConfigEntry[GlowCoordinator]


def missing_half_hours(slots: dict[datetime, float], end: datetime) -> int:
    """Half hours without a reading in the 24 hours up to ``end`` (the newest reading)."""
    return sum(1 for k in range(1, 49) if end - k * HALF_HOUR not in slots)


def join_words(words: list[str]) -> str:
    """ "a", "a and b", "a, b and c"."""
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def current_consents(consents: list[GlowConsent], now: datetime) -> dict[str, GlowConsent]:
    """The permission that counts for each fuel: the verified one that lasts longest.

    Glow keeps old, unverified records that have run out; they are left out.
    """
    best: dict[str, GlowConsent] = {}
    for consent in consents:
        fuel = CONSENT_FUELS.get(consent.kind)
        if fuel is None or not (consent.verified or (consent.valid_until and consent.valid_until > now)):
            continue
        known = best.get(fuel)
        if known is None or (consent.valid_until or now) > (known.valid_until or now):
            best[fuel] = consent
    return best


@dataclass(slots=True)
class Stream:
    """One meter's consumption resource and the statistics made from it."""

    fuel: Fuel
    resource: GlowResource
    suffix: str  # "" for the first meter of a fuel, "_2", "_3", ... for further ones
    cost_resource: GlowResource | None = None  # Glow's half-hourly cost of this meter, in pence
    priced: bool = True  # export: only while an export override exists

    @property
    def key(self) -> str:
        """Identifier used for devices and entities."""
        return f"{self.fuel.key}{self.suffix}"

    @property
    def energy_id(self) -> str:
        """Statistic ID of the kWh statistic."""
        return f"{DOMAIN}:{self.fuel.stat_key}{self.suffix}"

    @property
    def cost_id(self) -> str | None:
        """Statistic ID of the GBP statistic: the cost, or for export the money earned
        ("compensation" in the Energy dashboard). None if this stream isn't priced."""
        if self.fuel.tariff_fuel is None or not self.priced:
            return None
        kind = "compensation" if self.fuel.export else "cost"
        return f"{DOMAIN}:{self.fuel.key}_{kind}{self.suffix}"

    @property
    def cost_name(self) -> str:
        """Name of the GBP statistic."""
        if self.fuel.export:
            return f"Glow {self.fuel.name} earnings{self.label}"
        return f"Glow {self.fuel.tariff_fuel} cost{self.label}"

    @property
    def label(self) -> str:
        """Suffix for names of further meters."""
        return f" ({self.suffix[1:]})" if self.suffix else ""

    @property
    def title(self) -> str:
        """ "Electricity", "Gas", "Electricity export", "Gas (2)"."""
        return f"{self.fuel.name.removesuffix(' consumption').capitalize()}{self.label}"


@dataclass(slots=True)
class ReimportProgress:
    """Completed windows of an interrupted manual request for one meter."""

    start: datetime
    cursor: datetime
    end: datetime | None = None  # exclusive end of the requested range; None means up to now
    slots: dict[datetime, float] = field(default_factory=dict)


@dataclass(slots=True)
class BackfillProgress:
    """Successful first-import requests retained until the scan finishes or the entry unloads."""

    started: datetime
    cursor: datetime
    slots: dict[datetime, float] = field(default_factory=dict)
    empty: int = 0
    catchup_cursor: datetime | None = None


@dataclass(slots=True)
class StreamData:
    """What the sensors and diagnostics show for one stream after a run."""

    energy_id: str
    cost_id: str | None
    last_reading: datetime | None = None
    first_hour: datetime | None = None
    today_kwh: float | None = None
    today_cost: float | None = None
    prices: Prices | None = None
    api_tariff: tuple[float, float] | None = None
    rows_written: int = 0
    window_start: datetime | None = None
    missing_half_hours: int | None = None  # in the 24 hours up to the newest reading
    backfilled: bool = False  # this run fetched the whole history


@dataclass(slots=True)
class GlowData:
    """Result of one coordinator run."""

    streams: dict[str, StreamData] = field(default_factory=dict)
    last_run: datetime | None = None
    failed: dict[str, str] = field(default_factory=dict)  # stream key -> error


def build_streams(resources: list[GlowResource], override_fuels: Collection[str] = ()) -> list[Stream]:
    """Map Glow resources to the streams this integration imports.

    A meter priced by Glow is paired with the cost resource of the same classifier (plus
    ``.cost``) in the same virtual entity, in the order Glow lists them. Only a cost in pence is
    used. Export is priced only when ``override_fuels`` (the fuels with overrides) has it.
    """
    streams: list[Stream] = []
    for fuel in FUELS:
        matching = [r for r in resources if r.classifier == fuel.classifier]
        priced = fuel.glow_tariff or fuel.tariff_fuel in override_fuels
        costs = [
            r
            for r in resources
            if fuel.tariff_fuel
            and fuel.glow_tariff
            and r.classifier == f"{fuel.classifier}.cost"
            and (r.base_unit or "pence").lower() == "pence"
        ]
        for index, resource in enumerate(matching):
            same_ve = [r for r in matching if r.ve_id == resource.ve_id]
            ve_costs = [r for r in costs if r.ve_id == resource.ve_id]
            position = same_ve.index(resource)
            cost = ve_costs[position] if position < len(ve_costs) else None
            streams.append(Stream(fuel, resource, "" if index == 0 else f"_{index + 1}", cost, priced))
    return streams


def _uk_midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), TARIFF_TZ).astimezone(UTC)


def _priced_by_glow(resolver: TariffResolver, start: datetime, end: datetime) -> bool:
    """Whether any UK day from start to end is priced from Glow's tariff (no override)."""
    day = start.astimezone(TARIFF_TZ).date()
    last = end.astimezone(TARIFF_TZ).date()
    while day <= last:
        prices = resolver.for_day(day)
        if prices is not None and prices.source != "override":
            return True
        day += timedelta(days=1)
    return False


class GlowCoordinator(DataUpdateCoordinator[GlowData]):
    """Fetch readings for every stream and write its statistics."""

    config_entry: GlowConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: GlowConfigEntry,
        client: GlowClient,
        resources: list[GlowResource],
    ) -> None:
        minutes = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=minutes),
        )
        self.client = client
        self.resources = resources
        # Octopus Agile prices, for export overrides that follow them.
        self.octopus = OctopusClient(async_get_clientsession(hass))
        # The integration reloads when the overrides change, so this stays right.
        self.streams = build_streams(
            resources, {o.get(OV_FUEL) for o in entry.options.get(CONF_OVERRIDES, [])}
        )
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._stored: dict[str, Any] | None = None
        self._sync_lock = asyncio.Lock()
        self.request_pause = REQUEST_PAUSE
        self._reimports: dict[str, ReimportProgress] = {}
        self._backfills: dict[str, BackfillProgress] = {}
        # Glow's cost over a long range (first import, re-import, repricing), resumed after a failure.
        self._cost_jobs: dict[str, ReimportProgress] = {}
        # The connection to Hildebrand Glow, for the Glow Statistics page.
        self.activity = ActivityLog(hass, entry.entry_id)
        self.last_attempt: datetime | None = None  # end of the latest check, successful or not
        self.last_success: datetime | None = None  # end of the latest check that got any meter
        self.last_error: tuple[datetime, str] | None = None
        self.auth_failed = False
        self.consents: list[GlowConsent] = []
        self.consents_checked: datetime | None = None
        self._quiet: set[str] = set()  # streams already reported as quiet

    # ---------------------------------------------------------------- helpers

    @property
    def busy(self) -> bool:
        """Whether a check (or a re-import) is running now."""
        return self._sync_lock.locked()

    @property
    def next_check(self) -> datetime | None:
        """When the next scheduled check starts (roughly: the timer starts after each check)."""
        if self.last_attempt is None or self.update_interval is None:
            return None
        return self.last_attempt + self.update_interval

    @property
    def lookback(self) -> timedelta:
        """How far back each run rewrites the statistics."""
        return timedelta(days=self.config_entry.options.get(CONF_LOOKBACK_DAYS, DEFAULT_LOOKBACK_DAYS))

    @property
    def backfill(self) -> timedelta:
        """The furthest a first run looks back."""
        return timedelta(days=self.config_entry.options.get(CONF_BACKFILL_DAYS, DEFAULT_BACKFILL_DAYS))

    async def async_stored(self) -> dict[str, Any]:
        """Persisted tariff history and override fingerprints."""
        if self._stored is None:
            self._stored = await self._store.async_load() or {}
            self._stored.setdefault("tariff_history", {})
            self._stored.setdefault("override_fingerprint", {})
        return self._stored

    def _resolver(self, stream: Stream, stored: dict[str, Any]) -> TariffResolver:
        overrides = overrides_for(
            self.config_entry.options.get(CONF_OVERRIDES, []), stream.fuel.tariff_fuel or ""
        )
        history = stored["tariff_history"].get(stream.cost_id, [])
        octopus = {
            o.octopus: self.octopus.cached(o.octopus.product, o.octopus.region)
            for o in overrides
            if o.octopus
        }
        return TariffResolver(overrides, [tuple(h) for h in history], octopus)

    async def async_octopus_rates(self, stream: Stream, start: datetime, end: datetime) -> None:
        """Read the Octopus prices the stream's overrides need for [start, end) into the cache.

        Raises ``OctopusError`` if Octopus can't be reached.
        """
        for override in overrides_for(
            self.config_entry.options.get(CONF_OVERRIDES, []), stream.fuel.tariff_fuel or ""
        ):
            if override.octopus is None:
                continue
            first = max(start, _uk_midnight(override.start))
            last = min(end, _uk_midnight(override.end + timedelta(days=1))) if override.end else end
            if first < last:
                await self.octopus.async_rates(override.octopus.product, override.octopus.region, first, last)

    def _fingerprint(self, stream: Stream) -> str:
        return fingerprint(
            overrides_for(self.config_entry.options.get(CONF_OVERRIDES, []), stream.fuel.tariff_fuel or ""),
            glow_cost=stream.cost_resource is not None,
        )

    # ------------------------------------------------------------------- runs

    async def _async_update_data(self) -> GlowData:
        try:
            return await self.async_sync()
        except GlowAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GlowError as err:
            raise UpdateFailed(f"Glowmarkt API error: {err}") from err

    async def async_sync(
        self, force_start: datetime | None = None, force_end: datetime | None = None
    ) -> GlowData:
        """Fetch and write all streams; optionally limit the re-import fetch range."""
        async with self._sync_lock:
            stored = await self.async_stored()
            try:
                data = await self._async_sync_streams(stored, force_start, force_end)
            except GlowAuthError:
                self._note_auth_failure()
                raise
            self._note_sync(data, stored, force_start, force_end)
            await self._async_check_consents()
            await self._store.async_save(stored)
            if self.streams and len(data.failed) == len(self.streams):
                raise GlowConnectionError("; ".join(data.failed.values()))
            return data

    async def _async_sync_streams(
        self, stored: dict[str, Any], force_start: datetime | None, force_end: datetime | None
    ) -> GlowData:
        # A new manual range supersedes all pending meters, even if tariff or catchup fails.
        if force_start is not None:
            start = floor_hour(force_start)
            self._reimports = {
                rid: job
                for rid, job in self._reimports.items()
                if job.start == start and job.end == force_end
            }
        today = dt_util.now(TARIFF_TZ).date()
        previous_data = self.data
        data = GlowData(last_run=dt_util.utcnow())
        # Publishing a finished meter replaces self.data. Carry the others forward until
        # each succeeds, without attributing yesterday's readings to a new UK day.
        if self.data:
            same_day = self.data.last_run and self.data.last_run.astimezone(TARIFF_TZ).date() == today
            for key, previous in self.data.streams.items():
                pending = replace(previous, rows_written=0, window_start=None, backfilled=False)
                if not same_day:
                    pending.today_kwh = pending.today_cost = None
                    pending.prices = pending.api_tariff = None
                data.streams[key] = pending
        for stream in self.streams:
            try:
                data.streams[stream.key] = await self._async_run_stream(
                    stream, stored, today, force_start, force_end
                )
            except GlowAuthError:
                raise
            except GlowError as err:
                # Keep going with the other meters; this one is retried next refresh.
                _LOGGER.warning("Could not update %s: %s", stream.energy_id, err)
                data.failed[stream.key] = str(err)
                continue
            if force_end is not None and previous_data is not None:
                # A historical fetch must not make the latest-reading sensor go backwards.
                previous = previous_data.streams.get(stream.key)
                result = data.streams[stream.key]
                if (
                    previous
                    and previous.last_reading
                    and (result.last_reading is None or previous.last_reading > result.last_reading)
                ):
                    result.last_reading = previous.last_reading
                    result.missing_half_hours = previous.missing_half_hours
            # Show finished meters straight away; a first run can take many minutes.
            self.data = data
            self.async_update_listeners()
        if force_start is not None and not data.failed:
            self._reimports.clear()
        return data

    # ------------------------------------------ connection to Hildebrand Glow

    def _note_auth_failure(self) -> None:
        self.last_attempt = dt_util.utcnow()
        self.last_error = (self.last_attempt, "Bright rejected the saved email or password")
        self.auth_failed = True
        self.activity.add(
            ERROR,
            "Bright rejected the saved email or password. "
            "Log in again when Home Assistant asks (Settings → Devices & services).",
        )

    def _note_sync(
        self,
        data: GlowData,
        stored: dict[str, Any],
        force_start: datetime | None,
        force_end: datetime | None,
    ) -> None:
        """Record how the check went, and add what is worth knowing to the activity log."""
        now = dt_util.utcnow()
        self.last_attempt = now
        self.auth_failed = False
        latest_seen: dict[str, str] = stored.setdefault("latest_reading", {})
        done = [s for s in self.streams if s.key not in data.failed]
        if done:
            self.last_success = now
        if data.failed:
            first_error = next(iter(data.failed.values()))
            self.last_error = (now, first_error)
            failed = [s.title.lower() for s in self.streams if s.key in data.failed]
            self.activity.add(
                WARNING,
                f"Couldn't get {join_words(failed)} data from Glow ({first_error}). "
                "Trying again at the next check.",
            )
        new: list[str] = []
        imported = False
        newest: datetime | None = None
        for stream in done:
            result = data.streams.get(stream.key)
            latest = result.last_reading if result else None
            if result is None or latest is None:
                continue
            newest = max(newest or latest, latest)
            seen = dt_util.parse_datetime(latest_seen.get(stream.key) or "")
            latest_seen[stream.key] = latest.isoformat()
            if result.backfilled and seen is None and force_start is None:
                imported = True
                start = result.first_hour or latest
                self.activity.add(
                    INFO,
                    f"Imported the {stream.title.lower()} history: {uk_date(start)} "
                    f"to {uk_time(latest, now)}.",
                )
            elif seen is None or latest > seen:
                new.append(f"{stream.title.lower()} up to {uk_time(latest, now)}")
        if force_start is not None:
            if done:
                # The last hour before the (exclusive) end lies on the last day, even on 23-hour days.
                last_hour = force_end - HOUR if force_end else None
                span = (
                    f"{uk_date(force_start)} to {uk_date(last_hour)}"
                    if last_hour
                    else f"{uk_date(force_start)} on"
                )
                names = join_words([s.title.lower() for s in done])
                self.activity.add(INFO, f"Re-imported {names} from {span}.")
        elif new:
            self.activity.add(INFO, f"New readings saved: {join_words(new)}.")
        elif done and not data.failed and not imported:
            self.activity.add(
                INFO,
                f"Checked Glow: nothing new. Newest reading {uk_time(newest, now)}."
                if newest
                else "Checked Glow: no readings yet.",
            )
        # A meter that goes quiet is reported once, until readings arrive again.
        for stream in self.streams:
            result = data.streams.get(stream.key)
            if result is None or result.last_reading is None:
                continue
            if now - result.last_reading <= QUIET_AFTER:
                self._quiet.discard(stream.key)
            elif stream.key not in self._quiet:
                self._quiet.add(stream.key)
                self.activity.add(
                    WARNING,
                    f"No new {stream.title.lower()} readings since {uk_time(result.last_reading, now)}. "
                    "If this lasts, check that the Bright app shows them.",
                )

    async def _async_check_consents(self) -> None:
        """Once a day, ask until when Glow may read each meter, and warn before it runs out."""
        now = dt_util.utcnow()
        if self.consents_checked and now - self.consents_checked < CONSENT_CHECK_EVERY:
            return
        try:
            consents = await self.client.get_consents()
        except GlowError as err:
            _LOGGER.debug("Could not read Glow's meter permissions: %s", err)
            return
        self.consents_checked = now
        self.consents = consents
        for fuel, consent in current_consents(consents, now).items():
            until = consent.valid_until
            if until is None:
                continue
            if until <= now:
                self.activity.add(
                    ERROR,
                    f"Glow's permission to read your {fuel} meter ended on {uk_date(until)}. "
                    "Renew it in the Bright app.",
                )
            elif until - now <= CONSENT_WARN_BEFORE:
                self.activity.add(
                    WARNING,
                    f"Glow's permission to read your {fuel} meter ends on {uk_date(until)}. "
                    "Renew it in the Bright app.",
                )

    async def _async_run_stream(
        self,
        stream: Stream,
        stored: dict[str, Any],
        today: date,
        force_start: datetime | None,
        force_end: datetime | None,
    ) -> StreamData:
        api_tariff = None
        if stream.cost_id and stream.fuel.glow_tariff:
            tariff = await self.client.get_tariff(stream.resource.resource_id)
            if tariff is not None:
                api_tariff = (tariff.standing_charge, tariff.unit_rate)
                history = stored["tariff_history"].setdefault(stream.cost_id, [])
                seen = stored.setdefault("tariff_seen", {}).setdefault(stream.cost_id, {})
                # A split tariff switches between rates it has shown recently: not worth a line.
                news = note_tariff_seen(seen, history, today, tariff.standing_charge, tariff.unit_rate)
                record_api_tariff(history, today, tariff.standing_charge, tariff.unit_rate)
                if news:
                    self.activity.add(
                        INFO,
                        f"Glow's {stream.fuel.tariff_fuel} tariff{stream.label} changed to "
                        f"{tariff.unit_rate:g}p/kWh and {tariff.standing_charge:g}p a day.",
                    )
        await self.client.catchup(stream.resource.resource_id)
        result = await self._async_sync_stream(stream, stored, force_start, force_end)
        result.api_tariff = api_tariff
        return result

    async def _async_fetch_backfill(self, stream: Stream, now: datetime) -> dict[datetime, float]:
        """Walk back in 10-day windows until data runs out or the backfill limit is reached."""
        rid = stream.resource.resource_id
        progress = self._backfills.setdefault(rid, BackfillProgress(now, now))
        slots = progress.slots
        limit = progress.started - self.backfill
        while progress.cursor > limit:
            start = max(progress.cursor - MAX_PT30M_SPAN, limit)
            chunk = await self.client.get_readings(rid, start, progress.cursor)
            # Leave the cursor on a failed request, including after consecutive empty windows.
            progress.cursor = start
            slots.update(chunk)
            progress.empty = 0 if chunk else progress.empty + 1
            if progress.empty >= (BACKFILL_EMPTY_WINDOWS if slots else 2 * BACKFILL_EMPTY_WINDOWS):
                progress.cursor = limit
                break
            if self.request_pause:
                await asyncio.sleep(self.request_pause)
        if now > progress.started:
            if progress.catchup_cursor is None:
                # Recheck the latest hour in case the meter was behind when the scan began.
                latest = max(slots, default=progress.started)
                progress.catchup_cursor = floor_hour(max(latest, progress.started - MAX_PT30M_SPAN))
            # Keep each completed request even when catching up takes multiple API windows.
            while progress.catchup_cursor < now:
                end = min(progress.catchup_cursor + MAX_PT30M_SPAN, now)
                slots.update(await self.client.get_readings(rid, progress.catchup_cursor, end))
                progress.catchup_cursor = end
                if end < now and self.request_pause:
                    await asyncio.sleep(self.request_pause)
        del self._backfills[rid]
        _LOGGER.info(
            "Backfilled %s readings for %s (%s to %s)",
            len(slots),
            stream.energy_id,
            min(slots) if slots else None,
            max(slots) if slots else None,
        )
        return slots

    async def _async_fetch_reimport(
        self, rid: str, start: datetime, end: datetime | None, now: datetime
    ) -> dict[datetime, float]:
        """Resume the same date range after a failed request, keeping at most one job per meter."""
        fetch_end = min(now, end) if end is not None else now
        job = self._reimports.get(rid)
        if job is None or job.start != start or job.end != end or job.cursor > fetch_end:
            job = self._reimports[rid] = ReimportProgress(start, start, end)
        while job.cursor < fetch_end:
            window_end = min(job.cursor + MAX_PT30M_SPAN, fetch_end)
            job.slots.update(await self.client.get_readings(rid, job.cursor, window_end))
            job.cursor = window_end
            if window_end < fetch_end and self.request_pause:
                await asyncio.sleep(self.request_pause)
        return job.slots

    async def _async_fetch_cost(
        self, stream: Stream, start: datetime, end: datetime | None, now: datetime, long_range: bool
    ) -> dict[datetime, float] | None:
        """Glow's half-hourly cost (pence) of a meter from start to end (or now).

        A long range is fetched window by window and resumed after a failed request, so a
        retry continues where it stopped. None when the meter has no cost resource.
        """
        if stream.cost_resource is None:
            return None
        rid = stream.cost_resource.resource_id
        fetch_end = min(now, end) if end is not None else now
        if not long_range:
            slots = await self.client.get_readings(rid, start, fetch_end, pause=self.request_pause)
            if pending := self._cost_jobs.get(rid):
                pending.slots.update({t: v for t, v in slots.items() if pending.start <= t < pending.cursor})
            return slots
        job = self._cost_jobs.get(rid)
        if job is None or job.start > start or job.end != end or job.cursor > fetch_end:
            job = self._cost_jobs[rid] = ReimportProgress(start, start, end)
        while job.cursor < fetch_end:
            window_end = min(job.cursor + MAX_PT30M_SPAN, fetch_end)
            job.slots.update(await self.client.get_readings(rid, job.cursor, window_end))
            job.cursor = window_end
            if window_end < fetch_end and self.request_pause:
                await asyncio.sleep(self.request_pause)
        return {t: v for t, v in job.slots.items() if t >= start}

    async def _async_sync_stream(
        self,
        stream: Stream,
        stored: dict[str, Any],
        force_start: datetime | None,
        force_end: datetime | None,
    ) -> StreamData:
        hass = self.hass
        now = dt_util.utcnow()
        result = StreamData(energy_id=stream.energy_id, cost_id=stream.cost_id)
        last = await async_last_stat(hass, stream.energy_id)

        # 1. Fetch readings: everything on the first run, otherwise the look-back window
        #    (extended back to the last stored hour if Home Assistant was off for longer).
        if force_start is not None:
            fetch_start = floor_hour(force_start)
            slots = await self._async_fetch_reimport(stream.resource.resource_id, fetch_start, force_end, now)
            # A manual repair during an interrupted scan takes precedence over older samples.
            if pending := self._backfills.get(stream.resource.resource_id):
                covered_end = max(pending.started, pending.catchup_cursor or pending.started)
                pending.slots.update({t: v for t, v in slots.items() if pending.cursor <= t < covered_end})
        elif last is None or stream.resource.resource_id in self._backfills:
            slots = await self._async_fetch_backfill(stream, now)
            fetch_start = floor_hour(min(slots)) if slots else None
            result.backfilled = True
        else:
            fetch_start = floor_hour(min(now - self.lookback, last[0]))
            slots = await self.client.get_readings(
                stream.resource.resource_id, fetch_start, now, pause=self.request_pause
            )
        # Keep intervening refreshes from being overwritten by an older cached value.
        if pending := self._reimports.get(stream.resource.resource_id):
            pending.slots.update(
                {t: value for t, value in slots.items() if pending.start <= t < pending.cursor}
            )
        api_hours = hourly_from_slots(slots)
        if slots:
            result.last_reading = max(slots) + HALF_HOUR
            result.missing_half_hours = missing_half_hours(slots, result.last_reading)
        if fetch_start is None:
            _LOGGER.warning("Glow returned no readings for %s yet", stream.energy_id)
            return result

        # 2. Decide where to start rewriting. A changed set of tariff overrides (or a
        #    missing cost statistic) rewrites the whole history so all costs match.
        write_start = fetch_start
        rebuild_cost = False
        resolver = self._resolver(stream, stored) if stream.cost_id else None
        if stream.cost_id and resolver is not None and resolver.has_any and last is not None:
            saved_print = stored["override_fingerprint"].get(stream.cost_id)
            if (
                saved_print != self._fingerprint(stream)
                or await async_last_stat(hass, stream.cost_id) is None
            ):
                rebuild_cost = True
                write_start = EPOCH

        # 3. Hourly kWh: stored values, replaced by whatever Glow returned now.
        base, changes, first_stored = await async_window(hass, stream.energy_id, write_start)
        changes.update(api_hours)
        if rebuild_cost:
            write_start = min(first_stored or fetch_start, fetch_start)
        elif base == 0.0:
            # Nothing stored before: start at the first hour with data, not at an empty window.
            with_data = [h for h, v in changes.items() if h >= write_start and v > 0]
            if with_data:
                write_start = max(write_start, min(with_data))
        hours = [h for h in changes if h >= write_start]
        if not hours:
            return result
        end = max(hours)
        rows = build_rows(changes, write_start, end, base, 3)
        name = f"Glow {stream.fuel.name}{stream.label}"
        async_add_external_statistics(hass, energy_metadata(stream.energy_id, name), rows)
        result.rows_written = len(rows)
        result.window_start = write_start
        result.first_hour = min(first_stored, write_start) if first_stored else write_start

        today = dt_util.now(TARIFF_TZ).date()
        today_start = datetime.combine(today, datetime.min.time(), TARIFF_TZ).astimezone(UTC)
        result.today_kwh = round(sum(v for h, v in changes.items() if h >= today_start), 3)

        # 4. Cost: each hour's usage priced by Glow's half-hourly cost or kWh x unit rate (see
        #    hourly_costs), plus each UK day's standing charge in its first hour. Rows cover
        #    the same hours as the kWh statistic.
        if stream.cost_id and resolver is not None:
            result.prices = resolver.for_day(today)
            if not resolver.has_any:
                _LOGGER.warning(
                    "No tariff for %s: Glow returned none and no override is set; skipping cost",
                    stream.energy_id,
                )
                return result
            glow_pence = None
            if _priced_by_glow(resolver, write_start, end):
                glow_pence = await self._async_fetch_cost(
                    stream,
                    write_start,
                    force_end,
                    now,
                    long_range=rebuild_cost or result.backfilled or force_start is not None,
                )
            try:
                await self.async_octopus_rates(stream, write_start, end + HOUR)
            except OctopusError as err:
                # Earnings wait for the prices rather than being written as nothing.
                self.activity.add(
                    WARNING,
                    f"Couldn't get Octopus prices for {stream.title.lower()}: {err}. "
                    "Its earnings catch up at the next check.",
                )
                return result
            costs = hourly_costs(changes, write_start, end, resolver, glow_pence, slots)
            if rebuild_cost:
                cost_base = 0.0
            else:
                cost_base, stored_costs, _ = await async_window(hass, stream.cost_id, write_start)
                if force_end is not None:
                    # Rebase later sums without repricing those hours from rounded recorder kWh.
                    costs.update({h: value for h, value in stored_costs.items() if force_end <= h <= end})
            cost_rows = build_rows(costs, write_start, end, cost_base, 6)
            async_add_external_statistics(
                hass,
                cost_metadata(stream.cost_id, stream.cost_name),
                cost_rows,
            )
            result.today_cost = round(sum(v for h, v in costs.items() if h >= today_start), 6)
            stored["override_fingerprint"][stream.cost_id] = self._fingerprint(stream)
            if stream.cost_resource is not None:
                self._cost_jobs.pop(stream.cost_resource.resource_id, None)
        return result

    async def async_reimport(self, start: date, end: date | None = None) -> None:
        """Re-import an inclusive range of UK dates, or from start to now."""
        today = dt_util.now(TARIFF_TZ).date()
        if end is not None and (end < start or end > today):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_reimport_range")
        start_dt = datetime.combine(start, datetime.min.time(), TARIFF_TZ).astimezone(UTC)
        try:
            end_dt = (
                datetime.combine(end + timedelta(days=1), datetime.min.time(), TARIFF_TZ).astimezone(UTC)
                if end is not None
                else None
            )
            data = await self.async_sync(force_start=start_dt, force_end=end_dt)
        except GlowAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise ConfigEntryAuthFailed(str(err)) from err
        self.async_set_updated_data(data)
        if data.failed:
            raise GlowConnectionError("; ".join(f"{k}: {v}" for k, v in data.failed.items()))


__all__ = ["HOUR", "GlowConfigEntry", "GlowCoordinator", "GlowData", "Stream", "StreamData", "build_streams"]
