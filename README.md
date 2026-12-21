# Glow Statistics - Hildebrand for Energy Dashboard

A Home Assistant custom integration that imports the half-hourly readings of UK smart meters from
[Hildebrand Glow](https://glowmarkt.com/) (the Bright app, DCC data) as **long-term statistics**,
ready to select in the Energy dashboard.

UK smart-meter data often reaches Glow hours or days late. Integrations that only read "usage today"
never count readings that arrive after midnight. This one writes every reading into the hour it belongs
to, and each refresh rewrites the last 10 days, so late readings are added when they arrive.
Malformed or non-finite readings fail the request for that meter instead of being written as
measurements; a later refresh or re-import retry can retry the failed work. Explicit zero readings
and null (missing) slots are still handled as before.

What it creates:

| Statistic ID | Unit | Energy dashboard field |
| --- | --- | --- |
| `glow_statistics:electricity_consumption` | kWh | Electricity grid → Grid consumption |
| `glow_statistics:electricity_cost` | GBP | Grid consumption → "Use an entity tracking the total costs" |
| `glow_statistics:gas_consumption` | kWh | Gas consumption |
| `glow_statistics:gas_cost` | GBP | Gas → "Use an entity tracking the total costs" |
| `glow_statistics:electricity_export` | kWh | Return to grid (only if your meter reports export) |
| `glow_statistics:electricity_export_compensation` | GBP | Return to grid → "Use an entity tracking the total received money" (only with an [export override](#tariffs-and-cost)) |

These are *external statistics*: they have no entity or state class, so Home Assistant stores them
exactly as written. They need no `customize:`, template sensors or other YAML. The integration
also adds a few sensors for cards and automations:

| Entity (per fuel) | Meaning | Device / state class |
| --- | --- | --- |
| `sensor.glow_statistics_<fuel>_consumption_today` | kWh Glow has for today (UK day) so far | energy / `total`, `last_reset` = UK midnight |
| `sensor.glow_statistics_<fuel>_cost_today` | today's cost incl. standing charge | monetary / `total`, `last_reset` = UK midnight |
| `sensor.glow_statistics_<fuel>_unit_rate` | unit rate in use today (GBP/kWh) | `measurement` |
| `sensor.glow_statistics_<fuel>_standing_charge` | standing charge in use today (GBP/day) | `measurement` |
| `sensor.glow_statistics_<fuel>_latest_reading` | end of the newest half-hour Glow has | timestamp (diagnostic) |

The export meter has `sensor.glow_statistics_electricity_export_today` (kWh exported today) and,
with an export override, `..._export_earnings_today` (money earned today) and `..._export_rate`
(the export rate in force). Export has no standing charge.

Today's totals and current prices poll independently at the configured interval, even during a
long history import. Latest reading still follows the history import. Today's totals use completed
half-hours seen since UK midnight. At UK midnight, totals and rates become unavailable until
their first successful polls for the new day. Totals then stay unknown until a completed reading
arrives and may be partial. A measured zero counts, including the daily standing charge for a priced meter.
Daily cost uses the full reading precision even when the consumption sensor rounds to 0.001 kWh.
Today's cost uses Glow's half-hourly cost where Glow has one, so a split tariff isn't priced at
whichever rate is in force when it is asked.
If Glow omits the tariff, live sensors keep the last rate and standing charge received that UK
day until a new tariff arrives or the integration reloads. Without a live rate they use the
stored tariff history when available. Dated overrides still take priority.
Earlier slots omitted from a later response are kept for that UK day until reload or restart.

For the Energy dashboard, use the `glow_statistics:` statistics, not the "today" sensors. The
sensors only see readings that arrive before midnight, just like a "usage today" sensor.

It runs alongside other Glow integrations such as `hildebrandglow_dcc`. Its IDs, entities and
devices are all different, so you can compare the two.

## Installation

### HACS (custom repository)

1. In HACS, open the ⋮ menu → **Custom repositories**.
2. Add `https://github.com/pietrouk/ha-glow-statistics` with type **Integration**.
3. Search for **Glow Statistics - Hildebrand for Energy Dashboard**, download it, and restart Home Assistant.

### Manual

Copy `custom_components/glow_statistics/` into your Home Assistant `config/custom_components/`
folder, then restart Home Assistant.

## Setup

1. **Settings → Devices & services → Add integration → Glow Statistics - Hildebrand for Energy Dashboard**.
2. Enter the email address and password you use for the Bright app. They are stored in Home
   Assistant only and sent only to `api.glowmarkt.com`.
3. The first import runs in the background. It walks back in 10-day steps until Glow has no more
   data (at most the *backfill limit*, about 5 years by default). Each step is one API request, about
   one per second, so a few years of history takes a few minutes. Watch the
   [Glow Statistics page](#the-glow-statistics-page), the `..._latest_reading` sensor or
   **Developer tools → Statistics** for progress.

## The Glow Statistics page

The integration adds **Glow Statistics** to the sidebar. Every user can open it; only
administrators see its Settings tab, which holds all of the integration's settings. Each Glow
device's page in Home Assistant links to it, and **Configure** on the integration does too.

**Overview**

* *Energy cost, last 30 days*: the electricity and gas cost of the 30 full UK days up to
  yesterday, standing charges included, then the split: electricity and gas in £ and kWh, and
  export (money earned, with an export override; kWh only without one). With export earnings, the
  cost after them is shown too. It says *Complete* once Glow has readings from after
  yesterday, and *Yesterday still arriving* before then. A meter with readings on only some of the
  30 days (a short history, or readings that stopped) is flagged.
* A card per meter. The first row has kWh used (or exported) in the last 30 days, yesterday and
  today so far, each with its cost (or, for export, the money earned). Yesterday is compared with the average of the 7 days before.
  Below that are the unit rate and standing charge in use now, and whether they come from Glow or
  your override. A meter with no readings for over 3 days shows a note instead.

**Connection to Hildebrand Glow**

* *Connection*: the last successful check, the last problem, when the next check runs, how long
  the current sign-in lasts (it renews by itself), and until when Glow may read each meter (the
  MPAN and MPRN permissions). A permission that ends within 30 days, or has ended, is flagged: renew
  it in the Bright app.
* *Meters*: each meter's newest reading, the missing half hours in the 24 hours up to it, and its
  state: *Arriving*, *No new data* (nothing for over 3 days), *Last check failed* or *Waiting for
  the first import*.
* *Activity*: a plain-English log kept across restarts (the newest 200 lines), for example
  *Imported the gas history*, *New readings saved*, *Checked Glow: nothing new*, *Glow's electricity
  tariff changed*, *No new gas readings since …*, *Couldn't get electricity data from Glow*,
  *Glow's permission to read your gas meter ends on …* and *Settings changed on this page*. A line
  that repeats is counted instead of added again.

**Settings** (administrators):

* *Checking Glow*:
  * *Refresh interval* (default 60 min). Glow receives DCC data a few times a day, so polling more
    often gains nothing.
  * *Look-back window* (default 10 days). Each refresh fetches and rewrites this many days.
  * *Backfill limit* (default 1830 days). The furthest back the first import looks.
  * *Show this page in the sidebar* (default on).
* *Tariff overrides*: dated prices for one fuel, with optional time-of-day rates for electricity
  (see [Tariffs and cost](#tariffs-and-cost)), added and removed here.
* *Re-import*: fetch a date range again and rewrite its statistics.
* *Bright login*: a new email address or password for the same Glow account. Glow checks it before
  it is saved, and the password is never shown. If Glow rejects the saved password, Home Assistant
  asks you to log in again; entering it here works too, even while the integration can't start.
  To use a different Glow account, delete the integration and add it again.

Saving restarts the integration, which takes a few seconds.

**Configure** (**Settings → Devices & services → Glow Statistics**) links to the page. It only has
the *Show the Glow Statistics page in the sidebar* switch, so a hidden page can be brought back.

## Tariffs and cost

Costs are calculated per hour. Each UK day's standing charge goes in the first hour of that day,
which is 00:00 GMT or 23:00 UTC in summer. Prices include VAT.

* **By default** each half hour costs what Glow says it cost: the same half-hourly cost the Bright
  app shows. This follows split (time-of-use) tariffs, such as a cheaper rate overnight. The
  standing charge comes from Glow's tariff API.
* A half hour Glow hasn't priced yet, or a meter without Glow's cost, uses kWh × the unit rate from
  Glow's tariff API. Glow only reports the rate in force when asked. The integration records the
  changes it sees, keeping the last rate of each day, so later days keep the price that applied on
  that day. Days before the first recorded tariff use the oldest one. A day on a split tariff gets
  one rate this way, so it is only right once Glow's cost arrives, which the look-back window picks up.
* **Overrides** replace Glow's tariff for the days they cover. An override has a fuel, a first day,
  an optional last day, a standing charge (p/day) and a unit rate (p/kWh). An override without a
  last day lasts until the next override of that fuel starts. Days outside every override use Glow's
  tariff.
* Adding or removing an override recalculates the **whole** cost history. The kWh statistics do
  not change.
* **Export overrides** price what you sell to the grid, for example 15p/kWh on a Smart Export
  Guarantee tariff. Glow has no export tariff, so this is the only way export is priced. An export
  override has a first day, an optional last day and an export rate, and no standing charge. Once
  one exists, the integration writes `glow_statistics:electricity_export_compensation`: the money
  earned, nothing on days no export override covers.
* **Octopus Agile Outgoing**: instead of a fixed rate, an export override can follow Octopus's
  Agile Outgoing prices, which change every half hour and differ by region. Choose your region:
  the letter at the end of your tariff code (`E-1R-AGILE-OUTGOING-19-05-13-C` is London, C). Each
  half hour earns its own Agile price, today's earnings and the rate sensor follow them, and the
  product code (`AGILE-OUTGOING-19-05-13`) can be changed if Octopus moves you to a newer one. If
  Octopus can't be reached, earnings wait and catch up at the next check that reaches it. Removing every export override stops
  updating it but leaves what was written; delete it in **Developer tools → Statistics** if you
  no longer want it.
* **Time-of-day rates** (electricity and export overrides): for a split tariff, add time bands,
  each with its own unit rate, for example 8.5p/kWh from 00:00 to 06:00, or a better export rate
  from 16:00 to 19:00. The override's unit rate covers the hours no band does. Times are UK clock
  time on the hour or half hour, a band can run past midnight (23:30 to 05:30), and bands can't
  overlap; an override has at most 6. Each half hour is priced by the band it starts in, and the
  rate sensor shows the rate in force, switching on the half hour. If Glow already prices your
  split tariff correctly (check the Bright app), you don't need an electricity override at all.
* Updating to 1.0.0 recalculates the whole cost history once, from Glow's half-hourly cost. This
  fetches Glow's cost back to your first reading, about one request per 10 days per fuel, so a few
  years take a few minutes.

### Example

Gas was 31.28475p/day + 6.04695p/kWh until 26 Feb 2026, and 25.35p/day + 5.6868p/kWh from
27 Feb 2026. Electricity was 40.446p/day + 23.52p/kWh until 3 Sep 2026, and Glow's tariff after that.
Add three overrides:

| Fuel | First day | Last day | Standing charge (p/day) | Unit rate (p/kWh) |
| --- | --- | --- | --- | --- |
| Gas | 2020-01-01 | *(empty)* | 31.28475 | 6.04695 |
| Gas | 2026-02-27 | *(empty)* | 25.35 | 5.6868 |
| Electricity | 2020-01-01 | 2026-09-03 | 40.446 | 23.52 |

Use any first day that is earlier than your oldest data. 2020-01-01 is fine.

## Adding the statistics to the Energy dashboard

**Settings → Dashboards → Energy** (or the Energy dashboard's ⋮ → **Energy configuration**):

1. **Electricity grid → Add consumption** (or **Add grid connection**):
   * *Consumed energy*: **Glow electricity consumption** (`glow_statistics:electricity_consumption`).
   * *Cost*: choose **Use an entity tracking the total costs**, then **Glow electricity cost**
     (`glow_statistics:electricity_cost`).
   * If your meter reports export, set *Returned energy* to **Glow electricity export**. With an
     export override, set its *Compensation* to **Use an entity tracking the total received
     money** → **Glow electricity export earnings**
     (`glow_statistics:electricity_export_compensation`).
2. **Gas consumption → Add gas source**:
   * *Gas usage*: **Glow gas consumption** (`glow_statistics:gas_consumption`).
   * *Cost*: **Use an entity tracking the total costs** → **Glow gas cost**
     (`glow_statistics:gas_cost`).
3. Save. **Settings → Repairs** and the Energy configuration page should show no issues. The
   integration's tests run Home Assistant's own `energy/validate` on exactly this setup.

The pickers list a statistic once it has data, so wait for the first import to finish. If you also
keep another Glow integration in the dashboard, both are counted. Add the new statistics as an
extra grid or gas source only if you want to compare them, and then remove one of the two.

### Gas in m³?

The Glowmarkt API serves gas only in kWh. Its `gas.consumption` resource is converted from the
meter's m³ by Glow. There is no m³ statistic. kWh is what UK suppliers bill.

## How backfill and late data work

* The API returns readings in half-hour slots (UTC), at most 10 days per request. The integration
  sums them into UTC hours, which is how Home Assistant stores statistics.
* **First run:** it fetches everything as far back as Glow has data and writes one row per hour,
  with a running total starting at 0. If a readings request fails, the next refresh retries
  the failed window and reuses completed windows for that meter, including when catching up
  after a long interruption. Statistics are written once the scan finishes. Progress is held
  in memory and is lost on reload or restart.
* **Every refresh:** it asks Glow to fetch outstanding DCC data (`catchup`), then fetches the
  look-back window. It merges the readings with what is already stored and rewrites every hour from
  the start of the window. The running total continues from the last stored hour before the window.
  A reading that arrives three days late is added to its own hour, and every later hour's total
  moves up by the same amount. Hours before the window never change.
* If one meter updates while another times out, the failed meter keeps its last known
  reading timestamp until it succeeds again. Today's totals and prices are polled separately
  (see above), so a failed history import does not hold them back.
* If Home Assistant was off for longer than the window, the next refresh starts from the last
  stored hour.
* Hours Glow has no data for yet are not written. The statistics end at the newest reading.
* **Re-import:** the `glow_statistics.reimport` action (Developer tools → Actions) fetches
  everything from a date onwards and rewrites from there. Use it to fill a gap older than the window
  or to extend the backfill. Optionally set `end_date` to the last UK day to fetch (inclusive;
  no later than today). Later hourly consumption and costs are retained while their running
  totals reflect earlier corrections. Changing tariff overrides still triggers a full cost
  recalculation. Omit the end date to fetch up to now. If a readings request fails, run the
  action again with the same dates. The affected meter reuses completed 10-day windows in memory
  and retries the failed window. Meters that finished are reused without another readings request.
  Automatic refreshes update overlapping cached readings. Different dates discard unfinished
  progress immediately, even if the new request fails. A successful retry, reload or restart
  also clears progress. For example:

  ```yaml
  action: glow_statistics.reimport
  data:
    start_date: "2025-01-01"
  ```

* To start completely fresh, delete the integration, remove the `glow_statistics:` statistics in
  **Developer tools → Statistics**, and add the integration again.

## API notes

The integration uses `https://api.glowmarkt.com/api/v0-1/` with the Bright app's public
`applicationId`, following Glowmarkt's *API Description Individual User* (v1.7). The login token
lasts 7 days and is reused. Requests are spaced out during a backfill. A normal refresh makes about
seven requests per metered fuel at the default hourly interval (history, Glow's half-hourly cost,
catchup, current-day readings and cost, and separate tariff lookups for history and live prices). A
live tariff override skips one lookup. The cost comes from the meter's `<fuel>.consumption.cost`
resource; days covered by an override don't fetch it. Once a day it also asks
`user/verification/status` until when Glow may read each meter. Only the type (MPAN or MPRN),
whether it is verified and the end date are kept, not the number.

With an Octopus Agile Outgoing export override, the integration also reads Octopus's public
half-hourly prices for your region from `https://api.octopus.energy/v1/products/` (no login, and
nothing about you is sent). Past prices are kept in memory and not read again; working out the
whole history once takes about one request per month of history.

## Troubleshooting

* Download diagnostics from the integration's ⋮ menu. Credentials and resource IDs are redacted.
* Debug logging:

  ```yaml
  logger:
    logs:
      custom_components.glow_statistics: debug
  ```

## Development

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/python -m pytest
```

The tests use `pytest-homeassistant-custom-component` with fake Glowmarkt and Octopus APIs. They
cover the config flow, Configure, backfill, late-data correction, Glow tariff and override costs
(time-of-day rates included), export earnings (fixed and Octopus Agile Outgoing), Energy dashboard
validation, and the Glow Statistics page: its figures, activity log, meter permissions, settings
and Bright login (administrators only), device links and sidebar entry.

## Credits

Thanks to [@Deus193](https://github.com/Deus193) for the reliability improvements from their fork,
[Deus193/ha-glow-statistics](https://github.com/Deus193/ha-glow-statistics):

* Today's consumption, cost and price sensors poll on their own schedule, so a long history import
  no longer holds them back, and they expire at UK midnight.
* An interrupted first import retries only the window that failed instead of starting again.
* A failed re-import can be run again and reuses the windows that already succeeded.
* The re-import action takes an optional `end_date`.
* A meter that fails while another succeeds keeps its latest reading time.

Thanks to [@david40i9](https://github.com/david40i9) for the design of the Glow Statistics page.
Its Overview and its *Connection to Hildebrand Glow* section follow the Overview page and the
*Link to Bright* section of their integration,
[david40i9/ha-glow-dcc](https://github.com/david40i9/ha-glow-dcc). The code here is our own, without
their charts.

## Licence

MIT
