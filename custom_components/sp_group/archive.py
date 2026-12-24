"""Durable accumulation of SP's half-hourly AMI slots.

Home Assistant's long-term statistics are hour-aligned, so the 30-minute rows
the SP portal lists have no statistic to live in, and SP's own half-hour window
only reaches back ``AMI_HALF_HOUR_DAYS`` days. Every poll's slots are therefore
merged into one JSON file that keeps growing: the file, not the recorder, is
what a viewer page (or a spreadsheet) reads years later.

One file per Home Assistant instance. A second SP account would need its own,
since slots are keyed by start time alone.

The module is deliberately free of Home Assistant and domain imports so the
file logic can be tested on its own; callers pass ``PeriodReading``-like items
(anything with ``.start`` and ``.amount``).
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # typing only, never executed at runtime
    from .models import PeriodReading

SlotMap = dict[str, float]


def slot_key(item: PeriodReading) -> str:
    """The archive key of a slot: its start as an ISO-8601 string."""
    return item.start.isoformat()


def load(path: str) -> SlotMap:
    """Read the archive file.

    Raises ``FileNotFoundError`` when the file does not exist yet and
    ``ValueError`` when it holds something other than a slots object, so the
    caller can tell a first run from a corrupt one.
    """
    with open(path, encoding="utf-8") as handle:
        doc = json.load(handle)
    slots = doc.get("slots") if isinstance(doc, dict) else None
    if not isinstance(slots, dict):
        raise ValueError("archive holds no slots object")
    return {str(key): float(value) for key, value in slots.items()}


def merge(
    existing: SlotMap, items: Iterable[PeriodReading]
) -> tuple[SlotMap, bool]:
    """Fold one poll's slots into the archive; report whether anything moved.

    Keyed by start time, so a slot SP revises replaces its earlier value and a
    slot already archived is skipped. The keys are ISO-8601 at one fixed
    offset, which sorts the same way the chronology does.
    """
    merged = dict(existing)
    changed = False
    for item in sorted(items, key=lambda slot: slot.start):
        key = slot_key(item)
        if merged.get(key) != item.amount:
            merged[key] = item.amount
            changed = True
    return merged, changed


def save(path: str, slots: SlotMap, when: datetime) -> None:
    """Write the archive atomically: temp file first, then replace."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temp = f"{path}.tmp"
    doc = {
        "updated": when.isoformat(),
        "count": len(slots),
        "slots": {key: slots[key] for key in sorted(slots)},
    }
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(doc, handle, separators=(",", ":"))
    os.replace(temp, path)


def set_aside(path: str) -> None:
    """Move an unreadable file aside, ignoring one that is already gone."""
    with suppress(OSError):
        os.replace(path, f"{path}.corrupt")