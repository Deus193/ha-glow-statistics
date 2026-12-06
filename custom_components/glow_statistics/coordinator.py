"""Coordinator: fetch Glow readings and rewrite the hourly external statistics."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import GlowAuthError, GlowClient, GlowConnectionError, GlowError, GlowRateLimitError, GlowResource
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
from .statistics import (
    EPOCH,
    HOUR,
    async_last_stat,
    async_stored_rows,
    async_window,
    build_rows,
    cost_metadata,
    energy_metadata,
    floor_hour,
    hourly_costs,
)
from .tariffs import Prices, TariffResolver, fingerprint, overrides_for, record_api_tariff
from .reliability import ReadingCache, complete_hours, publication_matches
from .gaps import scan_gaps
from .live import ConsumptionCoordinator, TariffCoordinator

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1

type GlowConfigEntry = ConfigEntry[GlowCoordinator]


@dataclass(slots=True)
class Stream:
    """One meter's consumption resource and the statistics made from it."""

    fuel: Fuel
    resource: GlowResource
    suffix: str  # "" for the first meter of a fuel, "_2", "_3", ... for further ones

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
        """Statistic ID of the GBP statistic (None if this stream has no cost)."""
        if self.fuel.tariff_fuel is None:
            return None
        return f"{DOMAIN}:{self.fuel.key}_cost{self.suffix}"

    @property
    def label(self) -> str:
        """Suffix for names of further meters."""
        return f" ({self.suffix[1:]})" if self.suffix else ""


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
    pending_windows: int = 0
    publication_pending: bool = False


@dataclass(slots=True)
class GlowData:
    """Result of one coordinator run."""

    streams: dict[str, StreamData] = field(default_factory=dict)
    last_run: datetime | None = None
    failed: dict[str, str] = field(default_factory=dict)  # stream key -> error


def build_streams(resources: list[GlowResource]) -> list[Stream]:
    """Map Glow resources to the streams this integration imports."""
    streams: list[Stream] = []
    for fuel in FUELS:
        matching = [r for r in resources if r.classifier == fuel.classifier]
        for index, resource in enumerate(matching):
            streams.append(Stream(fuel, resource, "" if index == 0 else f"_{index + 1}"))
    return streams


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
        self.streams = build_streams(resources)
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._stored: dict[str, Any] | None = None
        self._sync_lock = asyncio.Lock()
        self.request_pause = REQUEST_PAUSE
        self._readings_cache = ReadingCache(hass.config.path(".storage", f"{DOMAIN}.{entry.entry_id}.sqlite3"))
        self.consumption = {
            stream.key: ConsumptionCoordinator(hass, entry, client, stream, self._readings_cache)
            for stream in self.streams
        }
        self.tariffs = {
            stream.key: TariffCoordinator(hass, entry, client, stream)
            for stream in self.streams if stream.cost_id
        }

    # ---------------------------------------------------------------- helpers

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
        return TariffResolver(overrides, [tuple(h) for h in history])

    def _fingerprint(self, stream: Stream) -> str:
        return fingerprint(
            overrides_for(self.config_entry.options.get(CONF_OVERRIDES, []), stream.fuel.tariff_fuel or "")
        )

    # ------------------------------------------------------------------- runs

    async def _async_update_data(self) -> GlowData:
        try:
            return await self.async_sync()
        except GlowAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except GlowError as err:
            raise UpdateFailed(f"Glowmarkt API error: {err}") from err

    async def async_sync(self, force_start: datetime | None = None, force_end: datetime | None = None) -> GlowData:
        """Fetch and write all streams; ``force_start`` re-imports from that time."""
        async with self._sync_lock:
            stored = await self.async_stored()
            today = dt_util.now(TARIFF_TZ).date()
            data = GlowData(last_run=dt_util.utcnow())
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
                    if self.data and stream.key in self.data.streams:
                        data.streams[stream.key] = self.data.streams[stream.key]
                    continue
                # Show finished meters straight away; a first run can take many minutes.
                self.data = data
                self.async_update_listeners()
            await self._store.async_save(stored)
            if self.streams and len(data.failed) == len(self.streams):
                raise GlowConnectionError("; ".join(data.failed.values()))
            return data

    async def _async_run_stream(
        self, stream: Stream, stored: dict[str, Any], today: date, force_start: datetime | None, force_end: datetime | None
    ) -> StreamData:
        api_tariff = None
        if stream.cost_id:
            tariff = await self.client.get_tariff(stream.resource.resource_id)
            if tariff is not None:
                api_tariff = (tariff.standing_charge, tariff.unit_rate)
                history = stored["tariff_history"].setdefault(stream.cost_id, [])
                record_api_tariff(history, today, tariff.standing_charge, tariff.unit_rate)
        await self.client.catchup(stream.resource.resource_id)
        result = await self._async_sync_stream(stream, stored, force_start, force_end)
        result.api_tariff = api_tariff
        return result

    async def _cached_readings(self, stream, start, end, *, resume=False, track=True):
        resource_id = stream.resource.resource_id
        cache = self._readings_cache
        async def persist(slots):
            await self.hass.async_add_executor_job(cache.save, resource_id, slots)

        complete = resume and await self.hass.async_add_executor_job(cache.complete, resource_id, start, end)
        async def cached(a, b):
            if await self.hass.async_add_executor_job(cache.complete, resource_id, a, b):
                return await self.hass.async_add_executor_job(cache.read, resource_id, a, b)
            return None

        if not complete:
            try:
                await self.client.get_readings(
                    resource_id, start, end, pause=self.request_pause, persist=persist,
                    cached=cached if resume else None,
                )
            except GlowAuthError:
                raise
            except GlowError:
                if track:
                    # Store the failed interval before propagating the error.
                    await self.hass.async_add_executor_job(cache.defer, resource_id, start, end, dt_util.utcnow())
                raise
        return await self.hass.async_add_executor_job(cache.read, resource_id, start, end)

    async def _recover_pending(self, stream, now):
        """Retry at most two due windows per refresh; keep them until published."""
        cache = self._readings_cache
        rid = stream.resource.resource_id
        recovered = {}
        finished = []
        for window in await self.hass.async_add_executor_job(cache.due, rid, now, 2):
            # Old pending windows may end on a half-hour boundary. Recover whole
            # UTC hours so both samples can contribute to a verified publication.
            start = floor_hour(window.start)
            end = floor_hour(window.end)
            if end < window.end:
                end += HOUR
            if end > floor_hour(now):
                continue
            try:
                slots = await self._cached_readings(stream, start, end, resume=True, track=False)
            except GlowAuthError:
                raise
            except GlowError as err:
                await self.hass.async_add_executor_job(cache.defer, rid, window.start, window.end, now)
                if isinstance(err, GlowRateLimitError):
                    break
                continue
            recovered.update(slots)
            if await self.hass.async_add_executor_job(cache.complete, rid, start, end):
                finished.append((start, end))
            else:
                # HTTP success with missing data is not recovery. Back off while
                # retaining any returned samples for later reconciliation.
                await self.hass.async_add_executor_job(cache.defer, rid, window.start, window.end, now)
        return recovered, finished

    async def _async_fetch_backfill(self, stream: Stream, now: datetime) -> dict[datetime, float]:
        """Resume a fixed historical scan from its last committed checkpoint."""
        cache = self._readings_cache
        rid = stream.resource.resource_id
        job = await self.hass.async_add_executor_job(
            cache.start_backfill, rid, floor_hour(now - self.backfill), now
        )
        end, empty, seen = job.cursor, job.empty, job.seen
        if not job.scanned:
            while end > job.start:
                midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
                start = max(midnight if end > midnight else end - MAX_PT30M_SPAN, job.start)
                chunk = await self._cached_readings(stream, start, end, resume=True)
                if chunk:
                    seen, empty = True, 0
                else:
                    empty += 1
                scanned = start <= job.start or empty >= (
                    BACKFILL_EMPTY_WINDOWS if seen else 2 * BACKFILL_EMPTY_WINDOWS
                )
                await self.hass.async_add_executor_job(
                    cache.advance_backfill, rid, end, start, empty, seen, scanned
                )
                end = start
                if scanned:
                    break
                if self.request_pause:
                    await asyncio.sleep(self.request_pause)
        # Reconstruct the entire scanned interval, including data downloaded before restart.
        return await self.hass.async_add_executor_job(cache.read, rid, end, job.end)

    def _submit_publication(self, stream, payload):
        """Replay exact rows with the same external statistic IDs."""
        name = f"Glow {stream.fuel.name}{stream.label}"
        rows = [{"start": datetime.fromtimestamp(ts, UTC), "sum": total} for ts, total in payload["energy"]]
        async_add_external_statistics(self.hass, energy_metadata(stream.energy_id, name), rows)
        if payload.get("cost") and stream.cost_id:
            cost_rows = [{"start": datetime.fromtimestamp(ts, UTC), "sum": total}
                         for ts, total in payload["cost"]]
            async_add_external_statistics(
                self.hass, cost_metadata(stream.cost_id, f"Glow {stream.fuel.tariff_fuel} cost{stream.label}"),
                cost_rows,
            )

    async def _confirm_publication(self, stream, payload):
        """Read back expected sums; never acknowledge on submission alone."""
        for statistic_id, rows, digits in (
            (stream.energy_id, payload["energy"], 3),
            (stream.cost_id, payload.get("cost", []), 6),
        ):
            if not rows:
                continue
            existing = await async_stored_rows(
                self.hass, statistic_id, datetime.fromtimestamp(rows[0][0], UTC)
            )
            observed = {int(when.timestamp()): total for when, total in existing}
            if not publication_matches(rows, observed, digits):
                return False
        await self.hass.async_add_executor_job(
            self._readings_cache.acknowledge_publication, stream.resource.resource_id, payload
        )
        return True

    async def _async_sync_stream(
        self, stream: Stream, stored: dict[str, Any], force_start: datetime | None, force_end: datetime | None
    ) -> StreamData:
        hass = self.hass
        now = dt_util.utcnow()
        now = floor_hour(now)
        result = StreamData(energy_id=stream.energy_id, cost_id=stream.cost_id)
        last = await async_last_stat(hass, stream.energy_id)
        rid = stream.resource.resource_id
        cache = self._readings_cache
        previous = await hass.async_add_executor_job(cache.publication, rid)
        if previous is not None:
            if not await self._confirm_publication(stream, previous):
                self._submit_publication(stream, previous)
                result.publication_pending = True
                result.pending_windows = await hass.async_add_executor_job(cache.pending_count, rid)
                if force_start is not None:
                    raise GlowConnectionError("Previous statistics publication is awaiting recorder verification; retry reimport")
                return result
            last = await async_last_stat(hass, stream.energy_id)
        job = await hass.async_add_executor_job(cache.backfill_job, rid)
        initial_backfill = force_start is None and (last is None or job is not None)
        if force_start is None and not initial_backfill:
            await hass.async_add_executor_job(scan_gaps, cache.path, rid, int(now.timestamp()))
        recovered, finished = ({}, []) if force_start is not None else await self._recover_pending(stream, now)
        fetched = []

        # 1. Fetch readings: everything on the first run, otherwise the look-back window
        #    (extended back to the last stored hour if Home Assistant was off for longer).
        if force_start is not None:
            fetch_start = floor_hour(force_start)
            fetch_end = min(now, force_end) if force_end is not None else now
            slots = await self._cached_readings(stream, fetch_start, fetch_end)
            fetched.append((fetch_start, fetch_end))
        elif initial_backfill:
            slots = await self._async_fetch_backfill(stream, now)
            fetch_start = floor_hour(min(slots)) if slots else None
        else:
            fetch_start = floor_hour(min(now - self.lookback, last[0]))
            try:
                slots = await self._cached_readings(stream, fetch_start, now)
                fetched.append((fetch_start, now))
            except GlowAuthError:
                raise
            except GlowError:
                if not recovered:
                    raise
                slots = {}
        # Keep newer values from the normal poll if the two ranges overlap.
        slots = recovered | slots
        if recovered:
            fetch_start = min(floor_hour(min(recovered)), fetch_start or now)
        # Only complete pairs may replace previously recorded hourly totals.
        api_hours = complete_hours(slots)
        if slots:
            result.last_reading = max(slots) + timedelta(minutes=30)
        if fetch_start is None:
            _LOGGER.warning("Glow returned no readings for %s yet", stream.energy_id)
            if initial_backfill:
                # An empty scan has no publication to acknowledge; allow another discovery attempt.
                await hass.async_add_executor_job(cache.finish_backfill, rid)
            result.pending_windows = await hass.async_add_executor_job(cache.pending_count, rid)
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
            with_data = [h for h in changes if h >= write_start]
            if with_data:
                write_start = max(write_start, min(with_data))
        hours = [h for h in changes if h >= write_start]
        if not hours:
            return result
        end = max(hours)
        rows = build_rows(changes, write_start, end, base, 3)
        result.rows_written = len(rows)
        result.window_start = write_start
        result.first_hour = min(first_stored, write_start) if first_stored else write_start

        # Resolve only fully populated windows, and only after recorder readback.
        resolved = []
        for a, b in finished + fetched:
            # Only acknowledge coverage actually represented by complete hours
            # included in this exact publication, not unrelated cached samples.
            if a < b and a == floor_hour(a) and b == floor_hour(b):
                hour = a
                while hour < b and hour in api_hours and write_start <= hour <= end:
                    hour += HOUR
                if hour == b:
                    resolved.append([int(a.timestamp()), int(b.timestamp())])
        result.pending_windows = await hass.async_add_executor_job(cache.pending_count, rid)

        today = dt_util.now(TARIFF_TZ).date()
        today_start = datetime.combine(today, datetime.min.time(), TARIFF_TZ).astimezone(UTC)
        result.today_kwh = round(sum(v for h, v in changes.items() if h >= today_start), 3)

        # Prepare both statistics before submission; the journal covers both.
        cost_rows = []
        if stream.cost_id and resolver is not None:
            result.prices = resolver.for_day(today)
            if resolver.has_any:
                costs = hourly_costs(changes, write_start, end, resolver)
                if rebuild_cost:
                    cost_base = 0.0
                else:
                    cost_base, _, _ = await async_window(hass, stream.cost_id, write_start)
                cost_rows = build_rows(costs, write_start, end, cost_base, 6)
                result.today_cost = round(sum(v for h, v in costs.items() if h >= today_start), 6)
            else:
                _LOGGER.warning("No tariff for %s; skipping cost", stream.energy_id)

        def serialise(stat_rows):
            return [[int(row["start"].timestamp()), row["sum"]] for row in stat_rows]

        payload = {
            "energy": serialise(rows),
            "cost": serialise(cost_rows),
            "resolved": resolved,
            "backfill": initial_backfill,
        }
        await hass.async_add_executor_job(cache.stage_publication, rid, payload)
        self._submit_publication(stream, payload)
        result.publication_pending = True
        if cost_rows:
            stored["override_fingerprint"][stream.cost_id] = self._fingerprint(stream)
        return result

    async def async_reimport(self, start: date, end: date | None = None) -> None:
        """Re-import an inclusive range of UK dates, or from start to now."""
        today = dt_util.now(TARIFF_TZ).date()
        if start > today or (end is not None and (end < start or end > today)):
            raise GlowConnectionError("Invalid re-import date range")
        start_dt = datetime.combine(start, datetime.min.time(), TARIFF_TZ).astimezone(UTC)
        end_dt = (datetime.combine(end + timedelta(days=1), datetime.min.time(), TARIFF_TZ).astimezone(UTC)
                  if end is not None else None)
        try:
            data = await self.async_sync(force_start=start_dt, force_end=end_dt)
        except GlowAuthError as err:
            self.config_entry.async_start_reauth(self.hass)
            raise ConfigEntryAuthFailed(str(err)) from err
        self.async_set_updated_data(data)
        if data.failed:
            raise GlowConnectionError("; ".join(f"{k}: {v}" for k, v in data.failed.items()))


__all__ = ["HOUR", "GlowConfigEntry", "GlowCoordinator", "GlowData", "Stream", "StreamData", "build_streams"]
