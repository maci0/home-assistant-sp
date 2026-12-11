"""Recorder-submission regressions, using real HA imports but a mocked recorder.

Run with ``python -m unittest tests.test_coordinator -v`` in an HA environment.
No live HA instance, database writes, SP calls, or reloads are involved.
"""

from __future__ import annotations

import importlib
import importlib.util
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from custom_components.sp_group.history import CumulativePoint
from custom_components.sp_group.models import SG_TZ


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "requires HA runtime")
class CoordinatorImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = importlib.import_module("custom_components.sp_group.coordinator")
        # Exercise the real submission methods without starting a coordinator,
        # registering listeners, or constructing a Home Assistant instance.
        self.coordinator = object.__new__(self.module.SpGroupCoordinator)
        self.coordinator.hass = Mock()
        self.coordinator._imported_premise = None
        self.coordinator._imported_points = {}
        self.hour = datetime(2026, 11, 30, 15, tzinfo=UTC)
        self.statistic_id = "sp_group:fixture_electricity"
        self.metadata: dict[str, object] = {"statistic_id": self.statistic_id}
        self.submit_patch = patch(
            "homeassistant.components.recorder.statistics.async_add_external_statistics"
        )
        self.submit = self.submit_patch.start()
        self.addCleanup(self.submit_patch.stop)

    def send(self, points: list[CumulativePoint], premise: str = "fixture") -> None:
        self.coordinator._add_external_statistics(
            premise,
            self.statistic_id,
            self.metadata,
            points,
            lambda point: point.cumulative,
        )

    def point(self, offset: int, value: float) -> CumulativePoint:
        return CumulativePoint(self.hour + timedelta(hours=offset), value)

    def test_unchanged_poll_does_not_enqueue_another_job(self) -> None:
        points = [self.point(0, 1.0), self.point(1, 2.0)]
        self.send(points)
        self.send(points)
        self.submit.assert_called_once()
        self.assertEqual(
            self.submit.call_args.args[2],
            [
                {"start": self.hour, "state": 1.0, "sum": 1.0},
                {"start": self.hour + timedelta(hours=1), "state": 2.0, "sum": 2.0},
            ],
        )

    def test_late_and_corrected_rows_are_submitted_behind_the_latest(self) -> None:
        self.send([self.point(0, 1.0), self.point(9, 1.0)])
        self.submit.reset_mock()
        self.send([self.point(0, 1.0), self.point(1, 2.0), self.point(9, 3.0)])
        self.submit.assert_called_once()
        self.assertEqual(
            self.submit.call_args.args[2],
            [
                {"start": self.hour + timedelta(hours=1), "state": 2.0, "sum": 2.0},
                {"start": self.hour + timedelta(hours=9), "state": 3.0, "sum": 3.0},
            ],
        )

    def test_submission_failure_keeps_the_old_cache_for_retry(self) -> None:
        before = [self.point(0, 1.0)]
        after = [self.point(0, 2.0), self.point(1, 3.0)]
        self.send(before)
        self.submit.side_effect = RuntimeError("synthetic submission failure")
        with self.assertRaisesRegex(RuntimeError, "synthetic submission failure"):
            self.send(after)
        self.assertEqual(
            self.coordinator._imported_points[self.statistic_id], {self.hour: 1.0}
        )
        self.submit.side_effect = None
        self.submit.reset_mock()
        self.send(after)
        self.assertEqual(len(self.submit.call_args.args[2]), 2)

    def test_cache_keeps_only_the_current_window_and_one_predecessor(self) -> None:
        self.send([self.point(-1, 0.5), self.point(0, 1.0), self.point(1, 2.0)])
        self.submit.reset_mock()
        self.send([self.point(1, 2.0)])
        self.submit.assert_not_called()
        self.assertEqual(
            self.coordinator._imported_points[self.statistic_id],
            {self.hour: 1.0, self.hour + timedelta(hours=1): 2.0},
        )

    def test_premise_change_resends_even_identical_values(self) -> None:
        points = [self.point(0, 1.0)]
        self.send(points)
        self.send(points, premise="another-premise")
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.coordinator._imported_premise, "another-premise")

    def test_fresh_coordinator_resends_the_loaded_window(self) -> None:
        points = [self.point(0, 1.0)]
        self.send(points)
        self.coordinator._imported_points = {}
        self.send(points)
        self.assertEqual(self.submit.call_count, 2)


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "requires HA runtime")
class CoordinatorCostTests(unittest.IsolatedAsyncioTestCase):
    async def test_changing_price_reprices_cost_without_resending_electricity(
        self,
    ) -> None:
        module = importlib.import_module("custom_components.sp_group.coordinator")
        coordinator: Any = object.__new__(module.SpGroupCoordinator)
        hour = datetime(2026, 11, 30, tzinfo=UTC)
        periods = (module.PeriodReading(start=hour, amount=2.0),)
        coordinator.hass = Mock()
        coordinator.entry = SimpleNamespace(options={"electricity_price": 0.29})
        coordinator._imported_premise = "fixture"
        coordinator._imported_points = {}
        coordinator._electricity_history_loaded = True
        coordinator._imported_price = None
        coordinator._now = hour
        coordinator._spec_cache = SimpleNamespace(
            view=lambda *args: SimpleNamespace(graph=periods, slots=())
        )
        usage = SimpleNamespace(
            premise_id="fixture", electricity=object(), gas=None, bills=(), ami_daily=()
        )
        with patch(
            "homeassistant.components.recorder.statistics.async_add_external_statistics"
        ) as submit:
            await coordinator._async_import_billed_history(usage)
            self.assertEqual(submit.call_count, 2)
            submit.reset_mock()
            await coordinator._async_import_billed_history(usage)
            submit.assert_not_called()
            coordinator.entry.options["electricity_price"] = 0.31
            await coordinator._async_import_billed_history(usage)
            submit.assert_called_once()
            self.assertEqual(
                submit.call_args.args[1]["statistic_id"],
                "sp_group:fixture_electricity_cost",
            )
            self.assertEqual(submit.call_args.args[2][0]["sum"], 0.62)
            submit.reset_mock()
            coordinator.entry.options = {}
            await coordinator._async_import_billed_history(usage)
            submit.assert_not_called()
            coordinator.entry.options = {"electricity_price": 0.31}
            await coordinator._async_import_billed_history(usage)
            submit.assert_called_once()


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "requires HA runtime")
class CoordinatorHistoryLoadTests(unittest.IsolatedAsyncioTestCase):
    async def test_seed_reads_only_electricity_and_keeps_one_predecessor(self) -> None:
        module = importlib.import_module("custom_components.sp_group.coordinator")
        coordinator: Any = object.__new__(module.SpGroupCoordinator)
        hour = datetime(2026, 11, 30, tzinfo=UTC)
        statistic_id = "sp_group:fixture_electricity"
        coordinator.hass = Mock()
        coordinator._now = hour
        coordinator._imported_premise = None
        coordinator._imported_points = {}
        executor = AsyncMock(
            return_value={
                statistic_id: [
                    {"start": (hour + timedelta(hours=i)).timestamp(), "sum": i + 3.0}
                    for i in range(-2, 2)
                ]
            }
        )
        with patch("homeassistant.components.recorder.get_instance") as recorder:
            recorder.return_value.async_add_executor_job = executor
            await coordinator._async_load_electricity_history("fixture", hour)
            await coordinator._async_load_electricity_history("fixture", hour)
            executor.assert_awaited_once()
            self.assertEqual(executor.call_args.args[4], {statistic_id})
            self.assertEqual(
                coordinator._imported_points[statistic_id],
                {
                    hour - timedelta(hours=1): 2.0,
                    hour: 3.0,
                    hour + timedelta(hours=1): 4.0,
                },
            )
            await coordinator._async_load_electricity_history("another", hour)
            self.assertEqual(executor.await_count, 2)

    async def test_midnight_repair_runs_through_the_full_import_path(self) -> None:
        module = importlib.import_module("custom_components.sp_group.coordinator")
        coordinator: Any = object.__new__(module.SpGroupCoordinator)
        hour = datetime(2026, 11, 30, 15, tzinfo=SG_TZ)
        midnight = hour + timedelta(hours=9)
        statistic_id = "sp_group:fixture_electricity"
        coordinator.hass = Mock()
        coordinator.entry = SimpleNamespace(options={})
        coordinator._now = midnight + timedelta(hours=8)
        coordinator._imported_premise = None
        coordinator._imported_points = {}
        coordinator._imported_price = None
        periods = tuple(
            module.PeriodReading(
                start=hour + timedelta(hours=i), amount=1.0 if i == 0 else 2.0
            )
            for i in range(9)
        )
        daily = (module.PeriodReading(start=midnight, amount=0.0),)
        coordinator._spec_cache = SimpleNamespace(
            view=lambda *args: SimpleNamespace(graph=periods + daily, slots=periods)
        )
        usage = SimpleNamespace(
            premise_id="fixture",
            electricity=object(),
            gas=None,
            bills=(),
            ami_daily=daily,
        )
        executor = AsyncMock(
            return_value={
                statistic_id: [
                    {"start": hour.timestamp(), "sum": 1.0},
                    {"start": midnight.timestamp(), "sum": 1.0},
                ]
            }
        )
        with (
            patch("homeassistant.components.recorder.get_instance") as recorder,
            patch(
                "homeassistant.components.recorder.statistics.async_add_external_statistics"
            ) as submit,
        ):
            recorder.return_value.async_add_executor_job = executor
            await coordinator._async_import_billed_history(usage)
            submit.assert_called_once()
            rows = submit.call_args.args[2]
            self.assertEqual(len(rows), 9)
            self.assertEqual(
                rows[0]["start"], (hour + timedelta(hours=1)).astimezone(UTC)
            )
            self.assertEqual(rows[-1]["start"], midnight.astimezone(UTC))
            self.assertEqual(rows[-1]["sum"], 17.0)
            submit.reset_mock()
            await coordinator._async_import_billed_history(usage)
            submit.assert_not_called()
            executor.assert_awaited_once()

    async def test_failed_seed_is_retried_not_marked_loaded(self) -> None:
        module = importlib.import_module("custom_components.sp_group.coordinator")
        coordinator: Any = object.__new__(module.SpGroupCoordinator)
        coordinator.hass = Mock()
        coordinator._now = datetime(2026, 11, 30, tzinfo=UTC)
        coordinator._imported_premise = None
        coordinator._imported_points = {}
        executor = AsyncMock(side_effect=RuntimeError("synthetic read failure"))
        with patch("homeassistant.components.recorder.get_instance") as recorder:
            recorder.return_value.async_add_executor_job = executor
            with self.assertRaisesRegex(RuntimeError, "synthetic read failure"):
                await coordinator._async_load_electricity_history(
                    "fixture", coordinator.now
                )
            self.assertFalse(coordinator._electricity_history_loaded)
            executor.side_effect = None
            executor.return_value = {}
            await coordinator._async_load_electricity_history(
                "fixture", coordinator.now
            )
            self.assertTrue(coordinator._electricity_history_loaded)


if __name__ == "__main__":
    unittest.main()
