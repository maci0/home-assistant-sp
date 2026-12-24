"""Poll SP Group usage on a fixed interval."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import archive
from .client import AuthError, SpGroupClient, UsageError, session_entry_data
from .const import (
    AMI_ARCHIVE_VERSION,
    CONF_ACCESS_TOKEN,
    CONF_ELECTRICITY_PRICE,
    CONF_ID_TOKEN,
    CONF_REFRESH_TOKEN,
    DOMAIN,
    OAUTH_ERROR_REQUIRES_VERIFICATION,
    SENSOR_KEY_ELECTRICITY,
    SENSOR_KEY_GAS,
    SENSOR_KEY_LAST_BILL,
    SLOW_POLL_MS,
    STATISTIC_KEY_ELECTRICITY_COST,
    STATISTIC_NAME_BILL,
    STATISTIC_NAME_ELECTRICITY,
    STATISTIC_NAME_ELECTRICITY_COST,
    STATISTIC_NAME_GAS,
    UNIT_KWH,
    UNIT_SGD,
    UPDATE_INTERVAL,
    parse_electricity_price,
    translated_error,
)
from .history import (
    CumulativePoint,
    HasStart,
    changed_points,
    cost_points,
    cumulative_points,
    external_statistic_id,
    monthly_bill_points,
    reconciled_cumulative_points,
    trim_unreported,
)
from .mapper import (
    SensorSpec,
    UsageViewCache,
    extra_attributes,
)
from .models import SG_TZ, PeriodReading, UsageReadings

_LOGGER = logging.getLogger(__name__)

_PointT = TypeVar("_PointT", bound=HasStart)

# One series to import: the sensor key, the periods behind it, and the
# recorder metadata the row needs.
_ImportedSeries = tuple[str, tuple[PeriodReading, ...], str, str | None, str]


def _cumulative(point: CumulativePoint) -> float:
    return point.cumulative


def _amount(point: PeriodReading) -> float:
    return point.amount


def half_hour_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
    """The entry's half-hour archive, readable only by the Home Assistant user.

    Not under ``www/``: Home Assistant serves that directory without a login,
    and half-hourly consumption shows when a home is occupied.
    """
    return Store(
        hass,
        AMI_ARCHIVE_VERSION,
        f"{DOMAIN}.{entry.entry_id}.half_hours",
        private=True,
        atomic_writes=True,
    )


class SpGroupCoordinator(DataUpdateCoordinator[UsageReadings]):
    def __init__(
        self, hass: HomeAssistant, client: SpGroupClient, entry: ConfigEntry
    ) -> None:
        super().__init__(
            hass,
            logger=_LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.entry = entry
        self.last_error: str | None = None
        # How the last poll went, kept for the diagnostics download: the log
        # line naming a failure scrolls away within the hour, and an operator
        # asking why the sensors are stale gets the log or nothing.
        self.last_poll_ms: int | None = None
        self.last_success: datetime | None = None
        self._stats_lock = asyncio.Lock()
        self._stats_task: asyncio.Task[None] | None = None
        self._stats_stopped = False
        self._imported_price: float | None = None
        self._imported_premise: str | None = None
        self._imported_points: dict[str, dict[datetime, float]] = {}
        self._electricity_history_loaded = False
        self._archive_store = half_hour_store(hass, entry)
        self._archive_lock = asyncio.Lock()
        # Slots by premise id, loaded from the store on first use.
        self._archive: dict[str, archive.SlotMap] | None = None
        self._spec_cache = UsageViewCache()
        self._now = self.client.clock.now()

    @property
    def sensor_specs(self) -> tuple[SensorSpec, ...]:
        """The current sensor specs, built once per poll for every entity."""
        return self._spec_cache.specs(self.data, self.now)

    def spec_for(self, key: str) -> SensorSpec | None:
        """One spec by key, so an entity does not scan the list to find it."""
        return self._spec_cache.spec_for(self.data, self.now, key)

    @property
    def now(self) -> datetime:
        """The clock reading the poll ran at, shared by specs and attributes.

        Read once per poll and held until the next one lands, so the specs the
        cache freezes and the attributes every entity asks for describe the same
        instant. A poll that fails leaves both describing the poll before it.
        """
        return self._now

    def extra_attributes(self, key: str) -> dict[str, object]:
        usage = self.data
        if usage is None:
            return {}
        now = self.now
        return extra_attributes(usage, key, now, self._spec_cache.view(usage, now))

    @property
    def electricity_price(self) -> float | None:
        """Fixed SGD/kWh price from the entry options, or None when unset."""
        raw = self.entry.options.get(CONF_ELECTRICITY_PRICE)
        try:
            return parse_electricity_price(raw)
        except ValueError as exc:
            # Options come from the flow as floats, but .storage can be edited.
            _LOGGER.warning("%s; no electricity cost series will be written", exc)
            return None

    async def async_options_updated(self) -> None:
        """Re-import the cost series when the configured price changed."""
        if self.electricity_price != self._imported_price:
            await self.async_import_billed_history()

    async def async_stop_stats_import(self) -> None:
        """Cancel an import still writing statistics when the entry goes away."""
        self._stats_stopped = True
        task = self._stats_task
        self._stats_task = None
        if task is None or task.done():
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _async_update_data(self) -> UsageReadings:
        started = time.monotonic()
        try:
            usage: UsageReadings = await self.hass.async_add_executor_job(
                self.client.fetch_usage
            )
        except (AuthError, UsageError) as exc:
            # Home Assistant logs the raised failure, with the entry it belongs
            # to. This line adds what that message cannot: how long the poll ran
            # before the read it names gave up. last_error is what the
            # diagnostics download reports once the entities are unavailable
            # and the log has scrolled away.
            self.last_error = str(exc)
            self.last_poll_ms = round((time.monotonic() - started) * 1000)
            _LOGGER.debug(
                "poll for %s failed after %d ms: %s",
                self.entry.title,
                self.last_poll_ms,
                exc,
            )
            raise self._update_error(exc) from exc
        self.last_error = None
        # The premise id is the account number, so it stays out of the log the
        # way the client keeps it out of the URLs it logs. The entry title
        # names the poll.
        self.last_poll_ms = round((time.monotonic() - started) * 1000)
        self._now = self.client.clock.now()
        self.last_success = self._now
        _LOGGER.debug(
            "poll for %s fetched usage in %d ms",
            self.entry.title,
            self.last_poll_ms,
        )
        if self.last_poll_ms > SLOW_POLL_MS:
            # A poll this slow refreshed every sensor, so nothing downstream of
            # the entities shows that it cost what it did.
            _LOGGER.warning(
                "poll for %s took %d ms and still completed every read",
                self.entry.title,
                self.last_poll_ms,
            )
        self._persist_session_if_changed()
        self._schedule_stats_import()
        # An archive failure must not take the poll down.
        try:
            await self._async_archive_ami(usage)
        except Exception:
            _LOGGER.exception(
                "failed to archive half-hour readings for %s", self.entry.title
            )
        return usage

    @staticmethod
    def _update_error(
        exc: AuthError | UsageError,
    ) -> UpdateFailed | ConfigEntryAuthFailed:
        """The entry-level failure a rejected read becomes.

        A verification requirement resolves on its own later, so it stays a
        retried update failure. Every other auth rejection is a verdict on the
        stored credentials and sends the entry into reauth. A read that never
        got that far is a transient failure worth retrying.
        """
        if isinstance(exc, AuthError):
            if exc.error_folded == OAUTH_ERROR_REQUIRES_VERIFICATION:
                return UpdateFailed(
                    str(exc), **translated_error("requires_verification", exc)
                )
            return ConfigEntryAuthFailed(
                str(exc), **translated_error("auth_failed", exc)
            )
        return UpdateFailed(str(exc), **translated_error("usage_failed", exc))

    def _persist_session_if_changed(self) -> None:
        session = self.client.session
        if session is None:
            return
        data = self.entry.data
        refresh = session.refresh_token or None
        stored_refresh = data.get(CONF_REFRESH_TOKEN) or None
        if (
            data.get(CONF_ACCESS_TOKEN) == session.access_token
            and data.get(CONF_ID_TOKEN) == session.id_token
            and stored_refresh == refresh
        ):
            return
        payload = session_entry_data(session, data[CONF_USERNAME])
        self.hass.config_entries.async_update_entry(self.entry, data=payload)

    def _schedule_stats_import(self) -> None:
        # A poll still in flight when the entry unloads finishes after
        # async_stop_stats_import, so the stop flag gates the reschedule too.
        if self._stats_stopped:
            return
        task = self._stats_task
        if task is not None and not task.done():
            return
        self._stats_task = self.hass.async_create_task(
            self.async_import_billed_history()
        )

    async def _async_load_archive(self) -> dict[str, archive.SlotMap]:
        """The archive, read from storage once. Call with the lock held.

        Home Assistant sets a file that is not JSON aside and reports it as
        missing. Content that parses to anything unexpected raises instead, so
        a poll never overwrites it.
        """
        if self._archive is None:
            raw = await self._archive_store.async_load()
            self._archive = {} if raw is None else archive.parse(raw)
        return self._archive

    async def _async_archive_ami(self, usage: UsageReadings) -> None:
        """Merge this poll's half-hour slots into the archive."""
        items = trim_unreported(usage.ami_hourly)
        if not items:
            return
        async with self._archive_lock:
            premises = await self._async_load_archive()
            merged, changed = archive.merge(premises.get(usage.premise_id, {}), items)
            if not changed:
                return
            updated = {**premises, usage.premise_id: merged}
            await self._archive_store.async_save({"premises": updated})
            self._archive = updated

    async def async_half_hours(
        self, start: datetime | None, end: datetime | None
    ) -> list[dict[str, str | float]]:
        """Archived slots of the current premise in ``[start, end)``."""
        async with self._archive_lock:
            premises = await self._async_load_archive()
        return archive.select(premises.get(self.data.premise_id, {}), start, end)

    async def async_import_billed_history(self) -> None:
        """Write billed period totals into recorder long-term statistics."""
        async with self._stats_lock:
            usage = self.data
            if usage is None:
                return
            try:
                await self._async_import_billed_history(usage)
            except Exception:
                _LOGGER.exception(
                    "failed to import billed statistics for %s", self.entry.title
                )

    def _imported_values(self, premise_id: str) -> dict[str, dict[datetime, float]]:
        """Last submitted values per series, reset when the premise changes."""
        if self._imported_premise != premise_id:
            self._imported_premise = premise_id
            self._imported_points = {}
            self._electricity_history_loaded = False
        return self._imported_points

    async def _async_load_electricity_history(
        self, premise_id: str, first: datetime
    ) -> None:
        """Seed reconciliation once, including archived hours and one predecessor.

        A reload must not replace archived hourly rows with daily totals just
        because those hours no longer fit in SP's half-hour window. Read via
        the recorder executor/API, never directly through its database.
        """
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        imported = self._imported_values(premise_id)
        if self._electricity_history_loaded:
            return
        statistic_id = external_statistic_id(premise_id, SENSOR_KEY_ELECTRICITY)
        history = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            datetime(1970, 1, 1, tzinfo=UTC),
            self.now + timedelta(days=1),
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        values = {
            datetime.fromtimestamp(row["start"], UTC): float(row["sum"])
            for row in history.get(statistic_id, [])
            if row.get("sum") is not None
        }
        predecessor = max((start for start in values if start < first), default=None)
        imported[statistic_id] = {
            start: value
            for start, value in values.items()
            if start >= first or start == predecessor
        }
        self._electricity_history_loaded = True

    def _add_external_statistics(
        self,
        premise_id: str,
        statistic_id: str,
        metadata: dict[str, object],
        points: Sequence[_PointT],
        value: Callable[[_PointT], float],
    ) -> None:
        """Submit new and corrected points, then remember this loaded window."""
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
        )

        if not points:
            return
        imported = self._imported_values(premise_id)
        previous = imported.get(statistic_id, {})
        fresh = changed_points(points, previous, value)
        if fresh:
            stats = [
                {"start": point.start, "state": value(point), "sum": value(point)}
                for point in fresh
            ]
            async_add_external_statistics(self.hass, metadata, stats)
        # Keep the loaded window and one predecessor to anchor rolling sums.
        # A synchronous submission failure leaves the old cache intact to retry.
        predecessor = max(
            (start for start in previous if start < points[0].start), default=None
        )
        snapshot = {point.start: value(point) for point in points}
        if predecessor is not None:
            snapshot[predecessor] = previous[predecessor]
        imported[statistic_id] = snapshot

    async def _async_import_billed_history(self, usage: UsageReadings) -> None:
        from homeassistant.components.recorder.models.statistics import (
            StatisticMeanType,
        )

        def metadata(
            key: str, name: str, unit: str, unit_class: str | None
        ) -> dict[str, object]:
            return {
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "name": name,
                "source": DOMAIN,
                "statistic_id": external_statistic_id(usage.premise_id, key),
                "unit_class": unit_class,
                "unit_of_measurement": unit,
            }

        price = self.electricity_price
        if usage.electricity is not None:
            view = self._spec_cache.view(usage, self.now)
            periods = view.graph or usage.electricity.periods
            if periods:
                await self._async_load_electricity_history(
                    usage.premise_id, min(item.start for item in periods)
                )
                hourly_days = {
                    item.start.astimezone(SG_TZ).date() for item in view.slots
                }
                daily_days = {
                    item.start.astimezone(SG_TZ).date() for item in usage.ami_daily
                } - hourly_days
                points = reconciled_cumulative_points(
                    periods,
                    self._imported_values(usage.premise_id).get(
                        external_statistic_id(usage.premise_id, SENSOR_KEY_ELECTRICITY),
                        {},
                    ),
                    daily_days,
                )
                self._add_external_statistics(
                    usage.premise_id,
                    external_statistic_id(usage.premise_id, SENSOR_KEY_ELECTRICITY),
                    metadata(
                        SENSOR_KEY_ELECTRICITY,
                        STATISTIC_NAME_ELECTRICITY,
                        UNIT_KWH,
                        "energy",
                    ),
                    points,
                    _cumulative,
                )
                cost_id = external_statistic_id(
                    usage.premise_id, STATISTIC_KEY_ELECTRICITY_COST
                )
                if price != self._imported_price:
                    # The cost series is a cumulative product of the price, so a
                    # new price has to reach the points already written. The
                    # recorder overwrites a row it already holds, so dropping
                    # the value cache re-sends the whole series at the new price;
                    # keeping it left the loaded window on the old price and
                    # repriced only what came after.
                    self._imported_values(usage.premise_id).pop(cost_id, None)
                if price is not None:
                    self._add_external_statistics(
                        usage.premise_id,
                        cost_id,
                        metadata(
                            STATISTIC_KEY_ELECTRICITY_COST,
                            STATISTIC_NAME_ELECTRICITY_COST,
                            UNIT_SGD,
                            None,
                        ),
                        cost_points(points, price),
                        _cumulative,
                    )
        if usage.gas is not None:
            points = cumulative_points(usage.gas.periods)
            if points:
                self._add_external_statistics(
                    usage.premise_id,
                    external_statistic_id(usage.premise_id, SENSOR_KEY_GAS),
                    metadata(
                        SENSOR_KEY_GAS,
                        STATISTIC_NAME_GAS,
                        usage.gas.unit,
                        "energy" if usage.gas.unit == UNIT_KWH else "volume",
                    ),
                    points,
                    _cumulative,
                )
        bill_points = monthly_bill_points(usage.bills)
        if bill_points:
            self._add_external_statistics(
                usage.premise_id,
                external_statistic_id(usage.premise_id, SENSOR_KEY_LAST_BILL),
                metadata(SENSOR_KEY_LAST_BILL, STATISTIC_NAME_BILL, UNIT_SGD, None),
                bill_points,
                _amount,
            )
        self._imported_price = self.electricity_price
