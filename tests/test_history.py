"""Billed periods become cumulative hourly points for Energy statistics."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.sp_group.client import _parse_ami_rows, _parse_period_start
from custom_components.sp_group.history import (
    CumulativePoint,
    changed_points,
    cost_points,
    cumulative_points,
    external_statistic_id,
    fold_half_hours,
    merge_ami_periods,
    monthly_bill_points,
    reconciled_cumulative_points,
    trim_unreported,
)
from custom_components.sp_group.mapper import electricity_view
from custom_components.sp_group.models import SG_TZ, BillInfo, PeriodReading

from .conftest import billed_totals_from_charts_payload, fixture_client, load_fixture


def test_cumulative_points_sum_fixture_currents() -> None:
    charts = json.loads(load_fixture("jarvis_charts.json"))
    expected_kwh, expected_m3 = billed_totals_from_charts_payload(charts)
    client = fixture_client()
    usage = client.fetch_usage()
    elec = cumulative_points(usage.electricity_periods)
    water = cumulative_points(usage.water_periods)
    assert elec[-1].cumulative == expected_kwh
    assert water[-1].cumulative == expected_m3
    assert elec[0].start.tzinfo is not None
    assert elec[0].start == elec[0].start.replace(minute=0, second=0, microsecond=0)


def test_same_hour_periods_collapse() -> None:
    start = datetime(2026, 6, 1, 0, 15, tzinfo=UTC)
    points = cumulative_points(
        (
            PeriodReading(start=start, amount=10.0),
            PeriodReading(start=start.replace(minute=45), amount=2.5),
        )
    )
    assert len(points) == 1
    assert points[0].cumulative == 12.5
    assert points[0].start.minute == 0


def test_cumulative_points_sort_unordered_periods() -> None:
    """The AMI feed is not ordered; a late row must not become a lower sum."""
    later = datetime(2026, 6, 1, 2, 0, tzinfo=UTC)
    earlier = later - timedelta(hours=1)

    points = cumulative_points(
        (
            PeriodReading(start=later, amount=2.0),
            PeriodReading(start=earlier, amount=1.0),
        )
    )

    assert [(point.start, point.cumulative) for point in points] == [
        (earlier, 1.0),
        (later, 3.0),
    ]


def test_trim_unreported_drops_trailing_zeros() -> None:
    start = datetime(2026, 8, 28, 15, 0, tzinfo=SG_TZ)
    trimmed = trim_unreported(
        (
            PeriodReading(start=start, amount=0.4),
            PeriodReading(start=start.replace(minute=30), amount=0.7),
            PeriodReading(start=start.replace(hour=16), amount=0.0),
            PeriodReading(start=start.replace(hour=16, minute=30), amount=0.0),
        )
    )
    assert len(trimmed) == 2
    assert trimmed[-1].amount == pytest.approx(0.7)


def test_trim_unreported_drops_everything_when_nothing_is_reported() -> None:
    """A brand new account has an all-zero AMI window, not a zero-length one."""
    start = datetime(2026, 8, 28, 15, 0, tzinfo=SG_TZ)

    assert (
        trim_unreported(
            (
                PeriodReading(start=start, amount=0.0),
                PeriodReading(start=start.replace(minute=30), amount=0.0),
            )
        )
        == ()
    )


def test_monthly_bill_points_one_per_month() -> None:
    client = fixture_client()
    usage = client.fetch_usage()
    points = monthly_bill_points(usage.bills)
    assert len(points) == 2
    assert points[0].amount == pytest.approx(323.26)
    assert points[1].amount == pytest.approx(203.69)
    assert points[0].start.tzinfo is not None
    assert points[0].start.hour == 16
    assert points[0].start.minute == 0
    assert points[0].start.month == 6
    assert points[1].start.month == 7


def test_monthly_bill_points_skip_undated_and_keep_the_latest_of_a_month() -> None:
    """A bill with no parseable date has no month, and a re-issued bill replaces."""
    points = monthly_bill_points(
        (
            BillInfo(
                amount_sgd=10.0,
                date=None,
                period=None,
                due_date=None,
                issued_at=None,
            ),
            BillInfo(
                amount_sgd=1.0,
                date=None,
                period=None,
                due_date=None,
                issued_at=datetime(2026, 6, 1, 0, 0, tzinfo=UTC),
            ),
            BillInfo(
                amount_sgd=2.0,
                date=None,
                period=None,
                due_date=None,
                issued_at=datetime(2026, 6, 20, 0, 0, tzinfo=UTC),
            ),
        )
    )

    # The month is anchored in SGT, so it lands at 16:00Z on the previous day.
    assert [(point.start, point.amount) for point in points] == [
        (datetime(2026, 5, 31, 16, 0, tzinfo=UTC), 2.0)
    ]


def test_fold_half_hours_sums_clock_hour() -> None:
    start = datetime(2026, 8, 2, 0, 0, tzinfo=SG_TZ)
    folded = fold_half_hours(
        (
            PeriodReading(start=start, amount=0.4),
            PeriodReading(start=start.replace(minute=30), amount=0.6),
        )
    )
    assert len(folded) == 1
    assert folded[0].amount == pytest.approx(1.0)
    assert folded[0].start.minute == 0


def test_merge_prefers_hourly_on_same_day() -> None:
    day = datetime(2026, 8, 2, 0, 0, tzinfo=SG_TZ)
    day_before = day - timedelta(days=1)
    daily = (
        PeriodReading(start=day_before, amount=99.0),
        PeriodReading(start=day, amount=88.0),
    )
    hourly = (
        PeriodReading(start=day, amount=1.0),
        PeriodReading(start=day.replace(hour=1), amount=2.0),
    )

    merged = merge_ami_periods(daily, hourly)

    # The hourly day wins; the day with no hourly data keeps its daily total.
    assert [(item.start, item.amount) for item in merged] == [
        (day_before, 99.0),
        (day, 1.0),
        (day.replace(hour=1), 2.0),
    ]


def test_electricity_graph_uses_ami_not_billed() -> None:
    client = fixture_client()
    usage = client.fetch_usage()
    graph = electricity_view(usage, client.clock.now()).graph
    assert sum(item.amount for item in graph) == pytest.approx(24.0)
    points = cumulative_points(graph)
    assert points[-1].cumulative == pytest.approx(24.0)


def test_empty_collections_produce_no_points() -> None:
    """A premise with nothing billed or metered still polls without a crash."""
    assert cumulative_points(()) == []
    assert monthly_bill_points(()) == ()
    assert fold_half_hours(()) == ()
    assert merge_ami_periods((), ()) == ()
    assert cost_points([], 0.3478) == []


def test_daily_points_survive_when_the_half_hour_feed_is_empty() -> None:
    """No half-hourly AMI means every day keeps its daily total, none dropped."""
    day = datetime(2026, 8, 2, tzinfo=SG_TZ)
    daily = (PeriodReading(start=day, amount=88.0),)

    assert merge_ami_periods(daily, ()) == daily


def test_a_premise_without_ami_graphs_its_billed_periods() -> None:
    """No AMI window anywhere: the graph is the billed series, not nothing."""
    client = fixture_client()
    usage = dataclasses.replace(client.fetch_usage(), ami_hourly=(), ami_daily=())

    graph = electricity_view(usage, client.clock.now()).graph

    assert graph == usage.electricity_periods
    assert graph, "the fallback needs billed periods to be meaningful"


def test_external_statistic_id_is_recorder_safe() -> None:
    assert external_statistic_id("2001590888", "electricity") == (
        "sp_group:2001590888_electricity"
    )


def test_cost_points_scale_cumulative_kwh() -> None:
    points = [
        CumulativePoint(
            start=datetime(2026, 9, 21, 0, tzinfo=SG_TZ), cumulative=8.4612
        ),
        CumulativePoint(
            start=datetime(2026, 9, 21, 1, tzinfo=SG_TZ), cumulative=8.5793
        ),
    ]

    cost = cost_points(points, 0.3478)

    assert [c.start for c in cost] == [p.start for p in points]
    assert cost[0].cumulative == pytest.approx(2.9428, abs=1e-4)
    assert cost[1].cumulative == pytest.approx(2.9839, abs=1e-4)


def test_changed_points_sends_everything_on_the_first_import() -> None:
    points = [
        CumulativePoint(start=datetime(2026, 9, 21, 0, tzinfo=UTC), cumulative=1.0),
        CumulativePoint(start=datetime(2026, 9, 21, 1, tzinfo=UTC), cumulative=2.0),
    ]

    assert changed_points(points, {}, lambda point: point.cumulative) == points


def test_changed_points_drops_only_unchanged_values() -> None:
    written = datetime(2026, 9, 21, 0, tzinfo=UTC)
    points = [
        CumulativePoint(start=written, cumulative=1.0),
        CumulativePoint(start=datetime(2026, 9, 21, 1, tzinfo=UTC), cumulative=2.0),
        CumulativePoint(start=datetime(2026, 9, 21, 2, tzinfo=UTC), cumulative=3.0),
    ]

    fresh = changed_points(points, {written: 1.0}, lambda point: point.cumulative)

    assert [point.start for point in fresh] == [point.start for point in points[1:]]


def test_changed_points_is_empty_when_the_values_did_not_move() -> None:
    points = [
        CumulativePoint(start=datetime(2026, 9, 21, 0, tzinfo=UTC), cumulative=1.0),
        CumulativePoint(start=datetime(2026, 9, 21, 1, tzinfo=UTC), cumulative=2.0),
    ]
    imported = {point.start: point.cumulative for point in points}

    assert changed_points(points, imported, lambda point: point.cumulative) == []


def test_changed_points_works_for_reissued_bill_periods() -> None:
    month = datetime(2026, 9, 1, tzinfo=UTC)
    bills = [PeriodReading(start=month, amount=42.0)]

    assert changed_points(bills, {month: 42.0}, lambda point: point.amount) == []
    assert changed_points(bills, {}, lambda point: point.amount) == bills
    assert changed_points(bills, {month: 40.0}, lambda point: point.amount) == bills


def test_late_evening_hours_are_imported_after_a_midnight_fallback() -> None:
    """A new-day daily placeholder must not strand the previous evening."""
    day = datetime(2026, 11, 30, tzinfo=SG_TZ)
    midnight = day + timedelta(days=1)
    before = cumulative_points(
        (
            PeriodReading(start=day.replace(hour=15), amount=1.0),
            PeriodReading(start=midnight, amount=0.0),
        )
    )
    after = cumulative_points(
        (
            PeriodReading(start=day.replace(hour=15), amount=1.0),
            *(
                PeriodReading(start=day.replace(hour=hour), amount=2.0)
                for hour in range(16, 24)
            ),
            PeriodReading(start=midnight, amount=0.0),
        )
    )

    imported = {point.start: point.cumulative for point in before}
    assert changed_points(after, imported, lambda point: point.cumulative) == after[1:]


def test_second_half_hour_corrects_an_already_imported_hour() -> None:
    hour = datetime(2026, 11, 30, 15, tzinfo=SG_TZ)
    first = PeriodReading(start=hour, amount=0.4)
    before = cumulative_points(fold_half_hours((first,)))
    after = cumulative_points(
        fold_half_hours(
            (first, PeriodReading(start=hour.replace(minute=30), amount=0.6))
        )
    )

    imported = {point.start: point.cumulative for point in before}
    assert changed_points(after, imported, lambda point: point.cumulative) == after


def test_a_correction_updates_all_affected_cumulative_totals() -> None:
    hour = datetime(2026, 11, 30, 15, tzinfo=SG_TZ)
    before = cumulative_points(
        tuple(
            PeriodReading(start=hour + timedelta(hours=i), amount=1.0) for i in range(3)
        )
    )
    after = cumulative_points(
        tuple(
            PeriodReading(
                start=hour + timedelta(hours=i), amount=2.0 if i == 1 else 1.0
            )
            for i in range(3)
        )
    )

    imported = {point.start: point.cumulative for point in before}
    assert changed_points(after, imported, lambda point: point.cumulative) == after[1:]


def test_daily_fallback_is_replaced_by_hourly_values() -> None:
    day = datetime(2026, 11, 30, tzinfo=SG_TZ)
    following_day = day + timedelta(days=1)
    before = cumulative_points(
        (
            PeriodReading(start=day, amount=40.0),
            PeriodReading(start=following_day, amount=1.0),
        )
    )
    after = cumulative_points(
        merge_ami_periods(
            (PeriodReading(start=day, amount=40.0),),
            (
                PeriodReading(start=day, amount=1.0),
                PeriodReading(start=day.replace(hour=1), amount=2.0),
                PeriodReading(start=following_day, amount=1.0),
            ),
        )
    )
    imported = {point.start: point.cumulative for point in before}

    assert changed_points(after, imported, lambda point: point.cumulative) == after


def test_a_historical_correction_updates_the_cost_series_too() -> None:
    hour = datetime(2026, 11, 30, tzinfo=SG_TZ)
    before = cost_points(
        cumulative_points(
            (
                PeriodReading(start=hour, amount=1.0),
                PeriodReading(start=hour + timedelta(hours=1), amount=1.0),
            )
        ),
        0.29,
    )
    after = cost_points(
        cumulative_points(
            (
                PeriodReading(start=hour, amount=2.0),
                PeriodReading(start=hour + timedelta(hours=1), amount=1.0),
            )
        ),
        0.29,
    )
    imported = {point.start: point.cumulative for point in before}

    assert changed_points(after, imported, lambda point: point.cumulative) == after
    assert [point.cumulative for point in after] == [0.58, 0.87]


def test_changed_points_keeps_zero_readings_and_does_not_mutate_the_cache() -> None:
    hour = datetime(2026, 11, 30, tzinfo=UTC)
    points = [CumulativePoint(start=hour, cumulative=0.0)]
    imported: dict[datetime, float] = {}

    assert changed_points(points, imported, lambda point: point.cumulative) == points
    assert imported == {}
    assert changed_points(points, {hour: 1.0}, lambda point: point.cumulative) == points
    assert changed_points(points, {hour: 0.0}, lambda point: point.cumulative) == []
    assert changed_points([], {hour: 0.0}, lambda point: point.cumulative) == []


def test_daily_window_rollover_preserves_recorded_hourly_detail() -> None:
    day = datetime(2026, 10, 31, tzinfo=SG_TZ)
    imported = {
        day - timedelta(hours=1): 100.0,
        day: 101.0,
        day + timedelta(hours=1): 102.0,
        day + timedelta(days=1): 103.0,
    }
    periods = (
        PeriodReading(start=day, amount=2.0),
        PeriodReading(start=day + timedelta(days=1), amount=1.0),
    )

    points = reconciled_cumulative_points(periods, imported, {day.date()})

    assert [(p.start, p.cumulative) for p in points] == [
        (day, 101.0),
        (day + timedelta(hours=1), 102.0),
        (day + timedelta(days=1), 103.0),
    ]
    assert changed_points(points, imported, lambda p: p.cumulative) == []


def test_older_correction_flows_through_preserved_hourly_increments() -> None:
    day = datetime(2026, 10, 31, tzinfo=SG_TZ)
    imported = {
        day - timedelta(days=1): 100.0,
        day: 101.0,
        day + timedelta(hours=1): 102.0,
        day + timedelta(days=1): 103.0,
    }
    periods = (
        PeriodReading(start=day - timedelta(days=1), amount=110.0),
        PeriodReading(start=day, amount=2.0),
        PeriodReading(start=day + timedelta(days=1), amount=1.0),
    )

    points = reconciled_cumulative_points(periods, imported, {day.date()})

    assert [p.cumulative for p in points] == [110.0, 111.0, 112.0, 113.0]


def test_recorded_hourly_consumption_wins_over_a_conflicting_daily_total() -> None:
    day = datetime(2026, 10, 31, tzinfo=SG_TZ)
    imported = {day: 1.0, day + timedelta(hours=1): 2.0}
    periods = (
        PeriodReading(start=day, amount=99.0),
        PeriodReading(start=day + timedelta(days=1), amount=1.0),
    )

    points = reconciled_cumulative_points(periods, imported, {day.date()})

    assert [p.cumulative for p in points] == [1.0, 2.0, 3.0]


def test_rolling_origin_keeps_only_a_predecessor_not_a_meter_reset() -> None:
    day = datetime(2026, 11, 1, tzinfo=SG_TZ)
    imported = {day - timedelta(days=1): 100.0, day: 102.0}
    periods = (
        PeriodReading(start=day, amount=2.0),
        PeriodReading(start=day + timedelta(days=1), amount=3.0),
    )

    points = reconciled_cumulative_points(periods, imported, set())

    assert [p.cumulative for p in points] == [102.0, 105.0]


def test_reconciliation_without_history_keeps_the_existing_first_import() -> None:
    day = datetime(2026, 11, 1, tzinfo=SG_TZ)
    periods = (PeriodReading(start=day, amount=2.0),)

    assert reconciled_cumulative_points(periods, {}, {day.date()}) == cumulative_points(
        periods
    )
    assert reconciled_cumulative_points((), {}, set()) == []


def test_a_single_recorded_daily_row_does_not_block_a_daily_correction() -> None:
    day = datetime(2026, 11, 1, tzinfo=SG_TZ)
    periods = (PeriodReading(start=day, amount=2.0),)
    imported = {day: 1.0}

    points = reconciled_cumulative_points(periods, imported, {day.date()})

    assert [p.cumulative for p in points] == [2.0]


def test_a_timestamp_with_no_utc_form_is_dropped_before_the_folds() -> None:
    """A naive stamp at the very start of the datetime range has no UTC form.

    It reads as SGT, so the SGT shift succeeds and the parser used to hand it
    on. Every recorder series then shifted the other way, and the shift raised
    OverflowError inside cumulative_points, which aborted the whole statistics
    import rather than skipping the one unusable slot.
    """
    unshiftable = "0001-01-01T00:00:00"
    body = {"history": [{"data": [{"date": unshiftable, "consumption": 1.5}]}]}

    periods = _parse_ami_rows(body)

    assert periods == ()
    assert list(cumulative_points(periods)) == []
    # The last day of the range is the mirror case: it has no SGT form.
    assert _parse_period_start("9999-12-31T23:59:59-08:00") is None
