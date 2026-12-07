# Delayed AMI imports and rolling history

## Problem

Polling every thirty minutes does not guarantee a newly published reading every
thirty minutes. SP can deliver several hours of half-hour readings together.
The latest-reading sensor records when HA receives the newest value; the
external electricity statistic is the historical consumption series for Energy.

The importer previously remembered only the newest submitted timestamp. After
Singapore midnight, a daily fallback point for the new day can advance that
watermark before the previous evening's AMI readings arrive. Those delayed
hours are then skipped, even though they are present in subsequent responses.
A second half-hour completing an already imported hour and corrections to
previously imported values are skipped for the same reason.

A representative sequence is:

1. Import readings through 15:00 on day D.
2. After midnight, import a daily placeholder at D+1 00:00.
3. Receive day D's missing 16:00–23:00 readings in a later poll.
4. A timestamp-only filter rejects all eight hours and does not correct the
   cumulative total at D+1 midnight.

This is independent of selecting the wrong sensor in Energy. The missing rows
were reproduced with the external statistic itself selected as the grid source.

## Why blindly reimporting the window is unsafe

The half-hour feed covers a rolling window; older days fall back to daily
points. Recorder may still have hourly rows for those days. A daily total shares
its midnight timestamp with the day's first hourly row. Overwriting only that
row with the whole day's cumulative sum makes the following hour negative.

The loaded historical window also moves forward. Recomputing sums from zero
when the oldest periods disappear changes their cumulative origin even though
the meter did not reset.

## Reconciliation

- `changed_points` compares timestamps and emitted values with the last known
  snapshot. Missing timestamps and revised values are submitted, even behind
  the newest timestamp. Unchanged values are omitted. Recomputing the full
  cumulative series ensures an earlier correction also updates affected later
  totals, including cost totals.
- Electricity reconciliation seeds its snapshot from HA's recorder API once
  per entry/premise load, using the recorder executor rather than direct SQL.
  A failed read is retried instead of marking the snapshot loaded.
- When a day has fallen back to daily source data but recorder has multiple
  hourly points for that day, reuse those recorded hourly increments. Earlier
  corrections still propagate through their recomputed cumulative totals.
  Finer recorded data wins over a conflicting daily total, matching the
  existing preference for hourly AMI over daily AMI.
- Retain the latest recorded predecessor before the loaded window to anchor
  its cumulative origin. After submission, keep only the current window and
  one predecessor in memory.
- A synchronous recorder-submission failure leaves the previous snapshot
  available for retry. A premise change clears the snapshot. Changing the
  electricity price invalidates only the cost snapshot.

The initial read currently queries that electricity statistic's stored history
from the epoch and then retains only the loaded window and predecessor. This
adds one read per entry load; the initial query's cost grows with stored history
although the retained cache is bounded.

The snapshot deduplicates recorder submissions; it is not an acknowledgement
that a queued job committed. An asynchronous recorder failure still requires
investigation/reload. Already corrupted archived hourly data is preserved, not
automatically reconstructed from unavailable source readings.

## Alternatives considered

- **Poll more often or force sensor updates:** cannot retrieve unpublished
  readings or correctly backdate a batch into ordinary sensor state history.
- **Reimport an arbitrary overlap:** misses older corrections and can leave
  downstream cumulative totals inconsistent.
- **Reimport everything unconditionally:** adds redundant writes and overwrites
  archived hourly midnight values unless finer detail is preserved.

Value reconciliation with recorded-detail preservation addresses all three
failure modes without changing polling frequency, statistic IDs, API requests,
entity identities, price configuration, or sensor state-class behavior.

## Regression coverage and validation

Pure history tests cover late evening readings after a midnight placeholder,
completion of a half-hour pair, historical corrections and downstream sums,
daily fallback replacement, corrected bills, cost totals, zero values,
retention of finer hourly history, and a rolling cumulative origin.

Coordinator tests use real HA imports with mocked recorder submissions. They
cover the full midnight repair path, unchanged polls, submission/read retry,
cache bounds, premise changes, cold imports, and electricity-price changes.
They can be run in an HA environment with:

```sh
python -m unittest tests.test_coordinator -v
```

These tests skip in the lightweight development environment, which does not
install Home Assistant. All ten coordinator tests passed against HA 2026.11.0 /
Python 3.14.10. Local lint, formatting, type checks, and the lightweight suite
also passed.

An additional live test with a fresh recovery backup found eight missing evening
hours on each of three consecutive days despite the correct external statistic
being selected in Energy. After installation, recorder gained all 24 missing
rows and corrected 25 cumulative values, exactly matching a preceding read-only
replay. All 1,571 earlier electricity rows were unchanged, with no new negative
transitions or duplicate timestamps. A follow-up refresh left all recorded SP
statistics unchanged. Longer-term publication-batch and midnight observation
was still pending when this result was recorded; browser chart rendering was
not claimed as verified.
