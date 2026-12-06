# Reliability development: 0.1.3-dev.1

Based on upstream v0.1.2, commit ab1e014015f45862d8c300a550f179c15a86de62. This branch is experimental, not a production release. Upstream MIT licence and attribution remain intact.

- Persist valid half-hour samples in a per-config-entry SQLite cache, with separate resource IDs.
- Split large failing HTTP 5xx reading ranges; do not split authentication or rate-limit failures.
- Retain successful subrequests even if a later subrequest fails.
- Reuse complete historical cache windows during initial backfill.
- Only complete hourly pairs replace existing hourly totals.
- Preserve the integration domain, config flow and external statistic IDs.

Run standalone regression tests: `python -m unittest discover -s tests -p test_reliability.py -v`.

Known limitations: cache persistence does not imply immediate recorder publication; a terminal request error still stops the meter sync. Partial historical intervals may require another run; upstream recorder gap representation and daily sensor aggregation need further review. Separate live/tariff coordinators, durable pending-window queue, range selection, data-freshness diagnostics and Home Assistant 2026.12 end-to-end validation are outstanding. Do not install over a production instance without a backup and staging test.

Next acceptance tests: HTTP 500 on 10-day/one-day requests, intermittent omissions, restart during backfill, recorder idempotency and corrections, tariffs and gas, DST transitions, full Home Assistant setup/reload/unload, and actual account comparison against Bright.

## 0.1.3-dev.2

Independent per-meter current-day and tariff coordinators now own the existing sensor entities. Historical recorder sync retains its own scheduler. Daily costs use observed half-hour totals and current tariff/overrides; diagnostics report per-meter freshness/completeness. Zero-consumption hours are preserved; historical query boundaries align to completed half-hours. Updated the original fake client for cache persistence and added integration regression cases for isolated failures. The historical pending-window queue, global API request throttle, date-bounded reimport, and end-to-end qualification are outstanding. No claim of production readiness.

## 0.1.3-dev.3

Added SQLite pending ranges, retry backoff, bounded recovery per refresh, a shared API request-start gate and numeric Retry-After cooldown, plus an optional inclusive UK end_date for reimport. Queue counts are exposed in diagnostics. Recovery ranges are cleared when recorder work is queued; recorder transaction acknowledgement, persistent unscanned backfill cursor, automatic detection of all missing intervals, cancellation, HTTP-date Retry-After support and full CI remain outstanding. Requests that fail before successful initial backfill still rely on cached completed ranges and a subsequent first import. No production release.

## 0.1.3-dev.4

Initial backfill now records a fixed per-resource scan range, cursor, empty-window count and completion state in SQLite. A successful scan is reconstructed from the cache, even after restart. Energy and cost rows are journaled together before recorder submission. Later refreshes read back each expected cumulative sum; incomplete publications are replayed without clearing the journal. Queue resolution and scanned-job removal are atomic only after readback matches; failed windows are eligible for clearance only when all half-hour samples are cached. Current-day polling now persists readings directly. Diagnostics expose scan boundaries and outstanding publications without raw resource IDs. Remaining limitations: manual reimport does not yet have its own durable cursor; missing intervals still need a dedicated scanner, incomplete history still appears as flat sums in recorder, and publication readback is deferred to the next refresh. Full Home Assistant CI, formatter and upgrade qualification are outstanding.

## 0.1.3-dev.5

Added a persistent, rotating historical gap scanner over observed meter coverage, scanning at most 14 days per regular refresh per meter, excluding incomplete boundary hours. Missing half-hours are distinguished from recorded zeros; new recovery ranges are grouped to at most one day, skipping overlaps with existing queued ranges without resetting their backoff. Scan cursor and queue insertion are atomic. Recovery aligns older half-hour windows to full UTC hours and backs off on successful but incomplete API responses. Queue acknowledgement requires every affected complete hour to be present in the publication journal, not merely in the cache. Diagnostics expose the last scan range and counts (Unix UTC seconds). The Energy dashboard may still display flat cumulative totals for gaps until recovery. Missing history outside the observed cache bounds, migration of existing recorder-only history, overlapping legacy failed ranges, durable manual jobs and actual daily-total reconciliation remain outstanding. Four new standalone scanner tests are available via PYTHONPATH=custom_components/glow_statistics python -m unittest discover -s tests -p test_gaps.py -v. Manual development only; no workflow execution required.

## 0.1.3-dev.5.1 — full configured-range discovery

The automatic coverage sweep now traverses the entire configured historical range in bounded 10-day windows, even with an empty cache or recorder-only history. It does not stop at empty API responses; completed cycles revisit after 30 days. HTTP failures are durably queued and recorded as failed observations; rate limits postpone work. Explicit reimports enqueue fixed UTC windows for every meter before any API work and resume through ordinary refreshes. Successful windows with complete hours are acknowledged atomically with recorder readback. Manual gaps are queued even outside observed bounds; empty successful scans are recorded as unknown, not confirmed zero consumption. New energy publication rows omit unknown hours while preserving genuine zeros and already recorded legacy rows. Existing Home Assistant frontends may still display gaps as zero/deltas, and historical tariff assumptions remain unchanged. The first historical import is now incremental, not an unbounded startup task. Existing integration tests that assumed full first-run import require adaptation; only standalone coverage-store tests have been executed for this increment. Manual development; no workflow run required. Complete source coverage is a scanning capability, not evidence that Glow has returned all actual readings.
