"""Diagnostics for Glow Statistics."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .coordinator import GlowConfigEntry
from .gaps import gap_status

TO_REDACT = {CONF_USERNAME, CONF_PASSWORD, "token", "resource_id", "ve_id", "ve_name", "unique_id", "title"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: GlowConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data
    stored = await coordinator.async_stored()
    jobs = {}
    publications = {}
    gap_scans = {}
    coverage = {}
    for stream in coordinator.streams:
        rid = stream.resource.resource_id
        job = await hass.async_add_executor_job(coordinator._readings_cache.backfill_job, rid)
        if job:
            jobs[stream.key] = {
                "start": job.start.isoformat(), "end": job.end.isoformat(),
                "cursor": job.cursor.isoformat(), "scanned": job.scanned,
                "scanned_seconds": job.scanned_seconds,
            }
        publications[stream.key] = bool(await hass.async_add_executor_job(
            coordinator._readings_cache.publication, rid
        ))
        gap_scans[stream.key] = await hass.async_add_executor_job(
            gap_status, coordinator._readings_cache.path, rid
        )
        coverage[stream.key] = await hass.async_add_executor_job(coordinator._coverage.status, rid)
    return {
        "backfill_jobs": jobs,
        "gap_scans": gap_scans,
        "historical_coverage": coverage,
        "publication_pending": publications,
        "entry": async_redact_data(
            {"title": entry.title, "unique_id": entry.unique_id, "data": dict(entry.data)}, TO_REDACT
        ),
        "options": dict(entry.options),
        "resources": [async_redact_data(asdict(r), TO_REDACT) for r in coordinator.resources],
        "streams": [
            {"key": s.key, "classifier": s.fuel.classifier, "energy_id": s.energy_id, "cost_id": s.cost_id}
            for s in coordinator.streams
        ],
        "last_update_success": coordinator.last_update_success,
        "last_run": data.last_run.isoformat() if data and data.last_run else None,
        "results": {
            key: {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in asdict(r).items()}
            for key, r in (data.streams.items() if data else [])
        },
        "history_failed_streams": sorted(data.failed) if data else [],
        "pending_history_windows": {
            stream.key: await hass.async_add_executor_job(
                coordinator._readings_cache.pending_count, stream.resource.resource_id
            )
            for stream in coordinator.streams
        },
        "live": {
            key: {
                "success": live.last_update_success,
                "last_reading": live.data.last_reading.isoformat() if live.data and live.data.last_reading else None,
                "slots_received": live.data.slots_received if live.data else 0,
                "slots_expected": live.data.slots_expected if live.data else 0,
            }
            for key, live in coordinator.consumption.items()
        },
        "tariffs": {key: tariff.last_update_success for key, tariff in coordinator.tariffs.items()},
        "tariff_history": stored.get("tariff_history", {}),
    }
