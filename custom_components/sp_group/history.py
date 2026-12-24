"""Shape usage and bill periods into the series written to HA statistics.

Billed Jarvis periods become cumulative points for the recorder, AMI half-hours
are folded to clock hours, and bills collapse to one point per calendar month.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from .const import DOMAIN
from .models import SG_TZ, BillInfo, PeriodReading


class HasStart(Protocol):
    """Anything a statistic row is timestamped by."""

    @property
    def start(self) -> datetime: ...


def changed_points[Started: HasStart](
    points: Sequence[Started],
    imported: Mapping[datetime, float],
    value: Callable[[Started], float],
) -> list[Started]:
    """New or revised values, including late points behind the latest timestamp.

    SP publishes AMI in delayed batches. A midnight daily fallback can arrive
    before the previous evening's half-hours, so a timestamp watermark loses
    those hours. Comparing the emitted values also picks up a completed hour
    and every downstream cumulative total affected by a historical correction.

    The caller remembers the loaded window and one predecessor after submitting
    the recorder job. An empty cache sends the whole window; the electricity
    caller seeds it from recorder history on load. Unchanged polls enqueue
    nothing. The submission cache is not a recorder acknowledgement.
    """
    return [
        point
        for point in points
        if point.start not in imported or value(point) != imported[point.start]
    ]


@dataclass(frozen=True)
class CumulativePoint:
    start: datetime
    cumulative: float


def cost_points(
    points: list[CumulativePoint] | tuple[CumulativePoint, ...], price: float
) -> list[CumulativePoint]:
    """Cumulative cost for a fixed unit price, e.g. SGD per kWh."""
    return [
        CumulativePoint(
            start=point.start, cumulative=round(point.cumulative * price, 4)
        )
        for point in points
    ]


def external_statistic_id(premise_id: str, key: str) -> str:
    """Recorder id for imported history, e.g. ``sp_group:2001590888_electricity``.

    Imported history must not share an id with a sensor: the recorder seeds
    its own running sum from short-term rows only, so a sensor with a
    ``total_increasing`` state class would get a second, conflicting sum.
    """
    return f"{DOMAIN}:{premise_id}_{key}"


def cumulative_points(
    periods: tuple[PeriodReading, ...] | list[PeriodReading],
) -> list[CumulativePoint]:
    ordered = sorted(periods, key=lambda item: item.start)
    total = 0.0
    points: list[CumulativePoint] = []
    for item in ordered:
        total += item.amount
        hour = item.start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        if points and points[-1].start == hour:
            points[-1] = CumulativePoint(start=hour, cumulative=total)
        else:
            points.append(CumulativePoint(start=hour, cumulative=total))
    return points


def reconciled_cumulative_points(
    periods: tuple[PeriodReading, ...],
    imported: Mapping[datetime, float],
    daily_days: set[date],
) -> list[CumulativePoint]:
    """Keep recorded hourly detail when the API window rolls back to daily.

    Daily totals and hourly readings share midnight as their first timestamp.
    Overwriting that hourly row with a whole day's total makes the following
    hour negative. Reuse the recorded hourly *increments* on those days instead;
    earlier corrections still flow into their new cumulative totals.

    One predecessor anchors the cumulative origin when the loaded window loses
    its oldest periods. Without it, a rolling window would reset the recorder's
    sums even though the physical meter did not reset.
    """
    if not periods:
        return []
    ordered = sorted(periods, key=lambda item: item.start)
    first = ordered[0].start.astimezone(UTC)
    previous = sorted(imported.items())
    total = next((value for start, value in reversed(previous) if start < first), 0.0)
    finer: dict[date, list[PeriodReading]] = {}
    previous_sum = 0.0
    for start, value in previous:
        day = start.astimezone(SG_TZ).date()
        if day in daily_days:
            finer.setdefault(day, []).append(
                PeriodReading(start=start, amount=value - previous_sum)
            )
        previous_sum = value

    resolved: list[PeriodReading] = []
    for item in ordered:
        recorded = finer.get(item.start.astimezone(SG_TZ).date(), [])
        resolved.extend(recorded if len(recorded) > 1 else (item,))
    return [
        CumulativePoint(start=point.start, cumulative=total + point.cumulative)
        for point in cumulative_points(resolved)
    ]


def trim_unreported(periods: tuple[PeriodReading, ...]) -> tuple[PeriodReading, ...]:
    """Drop trailing zero slots the AMI feed has not filled yet."""
    ordered = sorted(periods, key=lambda item: item.start)
    last_idx = -1
    for index, item in enumerate(ordered):
        if item.amount:
            last_idx = index
    if last_idx < 0:
        return ()
    return tuple(ordered[: last_idx + 1])


def fold_half_hours(periods: tuple[PeriodReading, ...]) -> tuple[PeriodReading, ...]:
    """Sum 30-minute AMI slots into SGT clock hours for Energy statistics."""
    buckets: dict[datetime, float] = {}
    for item in periods:
        hour = item.start.astimezone(SG_TZ).replace(minute=0, second=0, microsecond=0)
        buckets[hour] = buckets.get(hour, 0.0) + item.amount
    return tuple(
        PeriodReading(start=start, amount=amount)
        for start, amount in sorted(buckets.items())
    )


def monthly_bill_points(bills: tuple[BillInfo, ...]) -> tuple[PeriodReading, ...]:
    """One point per calendar month in SGT, using the issued bill amount."""
    by_month: dict[datetime, float] = {}
    for bill in bills:
        if bill.issued_at is None:
            continue
        month = bill.issued_at.astimezone(SG_TZ).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        by_month[month.astimezone(UTC)] = bill.amount_sgd
    return tuple(
        PeriodReading(start=start, amount=amount)
        for start, amount in sorted(by_month.items())
    )


def merge_ami_periods(
    daily: tuple[PeriodReading, ...],
    hourly: tuple[PeriodReading, ...],
) -> tuple[PeriodReading, ...]:
    """Prefer half-hourly AMI on days it covers; keep the daily point for the rest."""
    hourly_days = {item.start.astimezone(SG_TZ).date() for item in hourly}
    merged = [
        item for item in daily if item.start.astimezone(SG_TZ).date() not in hourly_days
    ]
    merged.extend(hourly)
    return tuple(sorted(merged, key=lambda item: item.start))


def recent_slots(
    slots: tuple[PeriodReading, ...], now: datetime, hours: int
) -> list[dict[str, str | float]]:
    """The newest ``hours`` of 30-minute slots, oldest first, as dicts.

    SP publishes AMI in delayed batches and Home Assistant rejects external
    statistics that start mid-hour, so the half-hour detail the web portal
    lists has no statistic to live in. Exposing the raw slots as an entity
    attribute lets a dashboard card render that table from data the client
    already fetched, without a second API round-trip.
    """
    cutoff = now - timedelta(hours=hours)
    return [
        {"start": item.start.isoformat(), "kwh": item.amount}
        for item in sorted(slots, key=lambda slot: slot.start)
        if item.start >= cutoff
    ]
