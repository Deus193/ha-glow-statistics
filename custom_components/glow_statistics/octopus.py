"""Octopus Energy's public half-hourly prices, for an export override on Agile Outgoing.

Agile prices change every half hour and differ by region (the 14 GB distribution areas, A to P;
London is C). Octopus publishes them, past and up to the end of tomorrow, without a login:

    GET https://api.octopus.energy/v1/products/{product}/electricity-tariffs/
        E-1R-{product}-{region}/standard-unit-rates/?period_from=...&period_to=...

Each result is one half hour, in p/kWh (export has no VAT), newest first, up to 1500 a page.
Nothing about the user is sent.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import aiohttp

API = "https://api.octopus.energy/v1/products/"
AGILE_OUTGOING = "AGILE-OUTGOING-19-05-13"  # Octopus's current Agile Outgoing product
PAGE_SIZE = 1500
TIMEOUT = aiohttp.ClientTimeout(total=60)
HALF_HOUR = timedelta(minutes=30)
MAX_PAGES = 200  # about 17 years of half hours; a guard against a paging loop
PRODUCT_CODE = re.compile(r"[A-Z0-9][A-Z0-9-]{2,63}")
REGIONS = {
    "A": "Eastern England",
    "B": "East Midlands",
    "C": "London",
    "D": "Merseyside and North Wales",
    "E": "West Midlands",
    "F": "North Eastern England",
    "G": "North Western England",
    "H": "Southern England",
    "J": "South Eastern England",
    "K": "South Wales",
    "L": "South Western England",
    "M": "Yorkshire",
    "N": "South Scotland",
    "P": "North Scotland",
}


class OctopusError(Exception):
    """Octopus's prices could not be read."""


def tariff_url(product: str, region: str) -> str:
    """The standard unit rates of one product in one region."""
    if not PRODUCT_CODE.fullmatch(product) or region not in REGIONS:
        raise OctopusError(f"Not an Octopus product and region: {product} {region}")
    return f"{API}{product}/electricity-tariffs/E-1R-{product}-{region}/standard-unit-rates/"


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


class OctopusClient:
    """Reads Agile prices; keeps what it has read, since past prices don't change."""

    def __init__(self, session: aiohttp.ClientSession, page_pause: float = 0.5) -> None:
        self._session = session
        self._page_pause = page_pause
        self._rates: dict[tuple[str, str], dict[datetime, float]] = {}
        # Past half hours Octopus had no price for, so they aren't asked for on every refresh.
        self._absent: dict[tuple[str, str], set[datetime]] = {}

    def cached(self, product: str, region: str) -> dict[datetime, float]:
        """Half-hour start (UTC) -> p/kWh, for everything read so far."""
        return self._rates.setdefault((product, region), {})

    async def async_rates(
        self, product: str, region: str, start: datetime, end: datetime
    ) -> dict[datetime, float]:
        """Prices of the half hours starting in [start, end), read from Octopus where missing.

        Raises ``OctopusError`` when they can't be read. Half hours Octopus hasn't priced yet
        (after tomorrow) are left out.
        """
        rates = self.cached(product, region)
        absent = self._absent.setdefault((product, region), set())
        missing = []
        slot = start
        while slot < end:
            if slot not in rates and slot not in absent:
                missing.append(slot)
            slot += HALF_HOUR
        if missing:
            rates.update(await self._read(product, region, missing[0], missing[-1] + HALF_HOUR))
            settled = datetime.now(UTC) - timedelta(days=2)
            absent.update(t for t in missing if t not in rates and t < settled)
        return {t: v for t, v in rates.items() if start <= t < end}

    async def _read(self, product: str, region: str, start: datetime, end: datetime) -> dict[datetime, float]:
        url: str | None = tariff_url(product, region)
        params: dict[str, str] | None = {
            "period_from": start.strftime("%Y-%m-%dT%H:%MZ"),
            "period_to": end.strftime("%Y-%m-%dT%H:%MZ"),
            "page_size": str(PAGE_SIZE),
        }
        out: dict[datetime, float] = {}
        for page in range(MAX_PAGES):
            if url is None:
                break
            if page:
                await asyncio.sleep(self._page_pause)
            try:
                async with self._session.get(url, params=params, timeout=TIMEOUT) as response:
                    if response.status == 404:
                        raise OctopusError(f"Octopus has no {product} prices for region {region}")
                    if response.status != 200:
                        raise OctopusError(f"Octopus answered HTTP {response.status}")
                    data = await response.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                raise OctopusError(f"Couldn't reach Octopus: {err}") from err
            try:
                for item in data["results"]:
                    slot = _when(item["valid_from"])
                    # Agile prices are half-hourly; a longer one covers each of its half hours.
                    until = _when(item["valid_to"]) if item.get("valid_to") else slot + HALF_HOUR
                    value = float(item["value_inc_vat"])
                    while slot < until and slot < end:
                        out[slot] = value
                        slot += HALF_HOUR
                url = data.get("next")
            except (KeyError, TypeError, ValueError) as err:
                raise OctopusError(f"Unexpected answer from Octopus: {err}") from err
            # The next page's link already has the query; only follow it on Octopus's own API.
            params = None
            if url and urlsplit(url).netloc != urlsplit(API).netloc:
                raise OctopusError("Octopus's next page is on another host")
        if url is not None:
            # Do not cache a partial response or mark unread past prices as absent.
            raise OctopusError("Octopus pagination limit reached before all prices were read")
        return out
