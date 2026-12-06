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
