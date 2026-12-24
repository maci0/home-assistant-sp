"""The half-hour archive: merging, reading back, and where it is stored."""

from __future__ import annotations

import importlib.util
import json
import stat
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.sp_group import archive
from custom_components.sp_group.history import recent_slots
from custom_components.sp_group.models import SG_TZ, PeriodReading

START = datetime(2026, 12, 1, tzinfo=SG_TZ)


def slot(index: int, amount: float) -> PeriodReading:
    return PeriodReading(start=START + timedelta(minutes=30 * index), amount=amount)


def test_merge_adds_late_slots_and_replaces_revised_ones() -> None:
    first, changed = archive.merge({}, [slot(0, 0.1), slot(2, 0.3)])
    assert changed
    second, changed = archive.merge(first, [slot(1, 0.2), slot(2, 0.4)])
    assert changed
    assert [row["kwh"] for row in archive.select(second, None, None)] == [0.1, 0.2, 0.4]
    assert archive.merge(second, [slot(1, 0.2)]) == (second, False)


def test_select_includes_the_start_and_excludes_the_end() -> None:
    slots, _ = archive.merge({}, [slot(index, index) for index in range(4)])
    start = slot(1, 0).start.astimezone(UTC)
    end = slot(3, 0).start.astimezone(UTC)
    assert [row["kwh"] for row in archive.select(slots, start, end)] == [1, 2]


@pytest.mark.parametrize(
    "raw",
    [
        [],
        {},
        {"premises": []},
        {"premises": {"p": []}},
        {"premises": {"p": {"not a time": 1.0}}},
        {"premises": {"p": {"2026-12-01T00:00:00": 1.0}}},
        {"premises": {"p": {START.isoformat(): "1.0"}}},
        {"premises": {"p": {START.isoformat(): float("nan")}}},
    ],
)
def test_parse_rejects_unexpected_content(raw: object) -> None:
    with pytest.raises(ValueError):
        archive.parse(raw)


def test_recent_slots_are_bounded_and_ordered() -> None:
    slots = (slot(4, 0.4), slot(0, 0.0), slot(2, 0.2))
    rows = recent_slots(slots, slot(4, 0).start, hours=1)
    assert rows == [
        {"start": slot(2, 0).start.isoformat(), "kwh": 0.2},
        {"start": slot(4, 0).start.isoformat(), "kwh": 0.4},
    ]


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "requires HA runtime")
class ArchiveStorageTests(unittest.IsolatedAsyncioTestCase):
    """Real Home Assistant storage and actions in a temporary directory."""

    async def asyncSetUp(self) -> None:
        from homeassistant.core import HomeAssistant

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name)
        self.hass = HomeAssistant(directory.name)
        self.addCleanup(self.hass.import_executor.shutdown)

    def coordinator(self, entry_id: str = "entry", premise_id: str = "p1") -> Any:
        import asyncio

        from custom_components.sp_group.coordinator import (
            SpGroupCoordinator,
            half_hour_store,
        )

        entry: Any = SimpleNamespace(entry_id=entry_id, title="fixture")
        coordinator: Any = object.__new__(SpGroupCoordinator)
        coordinator.hass = self.hass
        coordinator.entry = entry
        coordinator.data = self.usage(premise_id)
        coordinator._archive_store = half_hour_store(self.hass, entry)
        coordinator._archive_lock = asyncio.Lock()
        coordinator._archive = None
        return coordinator

    def usage(self, premise_id: str, *slots: PeriodReading) -> Any:
        return SimpleNamespace(premise_id=premise_id, ami_hourly=slots)

    async def test_slots_survive_a_restart_in_a_private_file(self) -> None:
        await self.coordinator()._async_archive_ami(self.usage("p1", slot(0, 0.5)))
        path = self.config / ".storage" / "sp_group.entry.half_hours"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertFalse((self.config / "www").exists())

        restarted = self.coordinator()
        await restarted._async_archive_ami(self.usage("p1", slot(1, 0.6)))
        rows = await restarted.async_half_hours(None, None)
        self.assertEqual([row["kwh"] for row in rows], [0.5, 0.6])

    async def test_accounts_and_premises_do_not_mix(self) -> None:
        first = self.coordinator("one", "p1")
        await first._async_archive_ami(self.usage("p1", slot(0, 1.0)))
        await first._async_archive_ami(self.usage("p2", slot(0, 2.0)))
        second = self.coordinator("two", "p1")
        await second._async_archive_ami(self.usage("p1", slot(0, 3.0)))
        self.assertEqual((await first.async_half_hours(None, None))[0]["kwh"], 1.0)
        self.assertEqual((await second.async_half_hours(None, None))[0]["kwh"], 3.0)

    async def test_an_unchanged_poll_does_not_write(self) -> None:
        coordinator = self.coordinator()
        usage = self.usage("p1", slot(0, 0.5))
        await coordinator._async_archive_ami(usage)
        with patch.object(coordinator._archive_store, "async_save") as save:
            await coordinator._async_archive_ami(usage)
        save.assert_not_called()

    async def test_unexpected_content_is_not_overwritten(self) -> None:
        coordinator = self.coordinator()
        await coordinator._archive_store.async_save({"premises": {"p1": []}})
        with self.assertRaises(ValueError):
            await coordinator._async_archive_ami(self.usage("p1", slot(0, 0.5)))
        path = self.config / ".storage" / "sp_group.entry.half_hours"
        self.assertEqual(json.loads(path.read_text())["data"], {"premises": {"p1": []}})

    async def test_the_action_returns_the_requested_range(self) -> None:
        from homeassistant.config_entries import ConfigEntryState
        from homeassistant.exceptions import ServiceValidationError

        from custom_components.sp_group import async_remove_entry, async_setup

        coordinator = self.coordinator()
        await coordinator._async_archive_ami(
            self.usage("p1", slot(0, 0.1), slot(1, 0.2), slot(2, 0.3))
        )
        entry: Any = SimpleNamespace(
            entry_id="entry",
            domain="sp_group",
            state=ConfigEntryState.LOADED,
            runtime_data=coordinator,
        )
        entries: Any = SimpleNamespace(
            async_get_entry=lambda entry_id: entry if entry_id == "entry" else None
        )
        self.hass.config_entries = entries
        await async_setup(self.hass, {})

        async def call(entry_id: str) -> Any:
            return await self.hass.services.async_call(
                "sp_group",
                "get_half_hours",
                {
                    "config_entry_id": entry_id,
                    "start": slot(1, 0).start.isoformat(),
                    "end": slot(2, 0).start.isoformat(),
                },
                blocking=True,
                return_response=True,
            )

        self.assertEqual(
            await call("entry"),
            {"slots": [{"start": slot(1, 0).start.isoformat(), "kwh": 0.2}]},
        )
        with self.assertRaises(ServiceValidationError):
            await call("missing")
        entry.state = ConfigEntryState.NOT_LOADED
        with self.assertRaises(ServiceValidationError):
            await call("entry")

        await async_remove_entry(self.hass, entry)
        path = self.config / ".storage" / "sp_group.entry.half_hours"
        self.assertFalse(path.exists())
