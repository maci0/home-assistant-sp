"""Merging and reading the archive of SP's half-hourly AMI slots.

Long-term statistics are hour-aligned and SP serves half-hours for only
``AMI_HALF_HOUR_DAYS`` days, so the coordinator keeps every slot it has seen in
Home Assistant's private storage. This module holds the parts that need no
Home Assistant import.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import datetime

from .models import PeriodReading

type SlotMap = dict[str, float]


def parse(raw: object) -> dict[str, SlotMap]:
    """Stored slots by premise id. Raises ``ValueError`` on any other content."""
    premises = raw.get("premises") if isinstance(raw, Mapping) else None
    if not isinstance(premises, Mapping):
        raise ValueError("archive holds no premises object")
    parsed: dict[str, SlotMap] = {}
    for premise_id, slots in premises.items():
        if not isinstance(slots, Mapping):
            raise ValueError("archive holds a premise without slots")
        parsed[str(premise_id)] = {
            _checked_key(key): _checked_amount(value) for key, value in slots.items()
        }
    return parsed


def _checked_key(key: object) -> str:
    if not isinstance(key, str) or datetime.fromisoformat(key).tzinfo is None:
        raise ValueError("archive holds a slot without a UTC offset")
    return key


def _checked_amount(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("archive holds a non-numeric amount")
    if not math.isfinite(value):
        raise ValueError("archive holds a non-finite amount")
    return float(value)


def merge(
    existing: Mapping[str, float], items: Iterable[PeriodReading]
) -> tuple[SlotMap, bool]:
    """Add one poll's slots; report whether anything changed.

    Slots are keyed by start time, so a value SP revises replaces the old one.
    """
    merged = dict(existing)
    for item in items:
        merged[item.start.isoformat()] = item.amount
    return merged, merged != existing


def select(
    slots: Mapping[str, float], start: datetime | None, end: datetime | None
) -> list[dict[str, str | float]]:
    """Slots with ``start <= slot < end``, oldest first."""
    rows = sorted((datetime.fromisoformat(key), key) for key in slots)
    return [
        {"start": key, "kwh": slots[key]}
        for at, key in rows
        if (start is None or at >= start) and (end is None or at < end)
    ]
