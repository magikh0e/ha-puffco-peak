"""Keeps the dab log up to date, stores it, and fills it from recorded history."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    COMPRESSED_STATE_LAST_UPDATED,
    COMPRESSED_STATE_STATE,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import DOMAIN
from .coordinator import PuffcoCoordinator
from .insights import DabLog, Replay, Stats, history_windows

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_MINOR_VERSION = 1
_SAVE_DELAY = 10

# Entities whose recorded history rebuilds the log, and the poll field each one
# shows.
_HISTORY_FIELDS = {
    ("sensor", "operating_state"): "operatingState",
    ("sensor", "target_temperature"): "userHeaterTempCommand",
    ("sensor", "total_heat_cycles"): "totalHeatCycles",
    ("select", "profile"): "selectedHeatCycle",
    ("sensor", "current_temperature"): "userHeaterTemp",
    ("sensor", "battery"): "battSoc",
    ("sensor", "chamber"): "heaterType",
    ("sensor", "charge_source"): "battChargeSource",
}
_TEMPERATURES = {"userHeaterTempCommand", "userHeaterTemp"}
# History is read and replayed a week at a time, so a long history never sits in
# memory at once: heater temperature and battery are recorded every few
# minutes even while the Peak is idle.
_HISTORY_WINDOW = timedelta(days=7)


def storage_key(address: str) -> str:
    """Where one Peak's log is stored, under .storage."""
    return f"{DOMAIN}.insights.{address.replace(':', '').lower()}"


class InsightsStore(Store[dict[str, Any]]):
    """Where a Peak's dab log is kept.

    A change to the stored format bumps STORAGE_MINOR_VERSION (or, if older
    versions can't read it, STORAGE_VERSION) and converts old data here.
    """

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict[str, Any]
    ) -> dict[str, Any]:
        # Version 1.1 is the first format; there is nothing older to convert.
        return old_data


class InsightsTracker:
    """Feeds coordinator updates into a DabLog and keeps it on disk."""

    def __init__(self, hass: HomeAssistant, coordinator: PuffcoCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.log = DabLog()
        self._store = InsightsStore(
            hass,
            STORAGE_VERSION,
            storage_key(coordinator.address),
            minor_version=STORAGE_MINOR_VERSION,
        )
        self.stats: Stats | None = None
        self._listeners: list[CALLBACK_TYPE] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._loaded_from_disk = False
        self._started = False
        self._stopped = False
        # Whether this log was rebuilt from the recorder's history.
        self.rebuilt = False
        # Whether the one rebuild from history is done (or had nothing to do).
        # Stored with the log, so a rebuild that fails runs again next start.
        self._history_done = False
        self._connections: int | None = None

    @property
    def history_done(self) -> bool:
        """Whether the one rebuild from history is done, or had nothing to do."""
        return self._history_done

    @property
    def loaded_from_disk(self) -> bool:
        """Whether a stored log was found at setup."""
        return self._loaded_from_disk

    async def async_load(self) -> None:
        """Load the stored log, before the sensors are added."""
        data = await self._store.async_load()
        if data is not None:
            self.log = DabLog(data)
            self._loaded_from_disk = True
            self._history_done = bool(data.get("history_done"))
        self._refresh_stats()

    async def async_start(self) -> None:
        """Fill a new log from history, then follow the device live."""
        if not self._history_done:
            try:
                rebuilt = await self._async_backfill()
            except Exception:
                # History is a bonus, so a failed rebuild must never stop setup.
                _LOGGER.exception(
                    "Could not rebuild dab insights from history; "
                    "it will be tried again at the next start"
                )
            else:
                if self._stopped:
                    # Unloaded during the rebuild: it runs again next time.
                    return
                if rebuilt is not None:
                    # The recorder's history runs up to now, so it covers what
                    # was logged live since an earlier attempt failed, except
                    # anything older than the recorder keeps.
                    self.log = self.log.keep_older_than(rebuilt)
                    self.rebuilt = True
                self._history_done = True
            if self._stopped:
                return
            self._store.async_delay_save(self._data, 0)
            self._refresh_stats()
            self._notify()
        if self._stopped:
            return
        self._started = True
        self._unsubs.append(self.coordinator.async_add_listener(self._on_update))
        self._unsubs.append(
            async_track_time_change(
                self.hass, self._on_midnight, hour=0, minute=0, second=1
            )
        )
        self._on_update()

    async def async_stop(self) -> None:
        """Stop following the device and write the log out now.

        Not before it started: a log cut off mid-rebuild would be kept, and the
        rebuild would never run again.
        """
        self._stopped = True
        while self._unsubs:
            self._unsubs.pop()()
        if self._started:
            await self._store.async_save(self._data())

    @callback
    def _data(self) -> dict[str, Any]:
        """What's stored: the log, and whether its history rebuild is done."""
        return {**self.log.as_dict(), "history_done": self._history_done}

    @callback
    def async_add_listener(self, update: CALLBACK_TYPE) -> Callable[[], None]:
        """Call update when the stats change; returns a function that stops it."""
        self._listeners.append(update)
        return lambda: self._listeners.remove(update)

    @callback
    def _refresh_stats(self) -> None:
        """Work the stats out again; until the first reading there are none."""
        if self.log.last_count is None:
            self.stats = None
        else:
            self.stats = self.log.stats(dt_util.now())

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    @callback
    def _on_update(self) -> None:
        if not self.coordinator.last_update_success:
            self.log.link_lost()
            return
        if not self.coordinator.data:
            return
        if self.coordinator.connections != self._connections:
            # Reconnected since the last reading.
            self._connections = self.coordinator.connections
            self.log.link_lost()
        had_count = self.log.last_count is not None
        if self.log.observe(self.coordinator.data, dt_util.now()):
            self._store.async_delay_save(self._data, _SAVE_DELAY)
        elif had_count or self.log.last_count is None:
            return
        self._refresh_stats()
        self._notify()

    @callback
    def _on_midnight(self, _now: datetime) -> None:
        self._refresh_stats()
        self._notify()

    # -- history -------------------------------------------------------------
    async def _async_backfill(self) -> DabLog | None:
        """A log replayed from the recorder's history of this Peak's own sensors.

        None if there is no history to replay.
        """
        if "recorder" not in self.hass.config.components:
            return None
        # Imported here: the recorder is optional (an after-dependency).
        from homeassistant.components.recorder import get_instance, history

        registry = er.async_get(self.hass)
        entity_ids: dict[str, str] = {}
        for (platform, key), field in _HISTORY_FIELDS.items():
            entity_id = registry.async_get_entity_id(
                platform, DOMAIN, f"{self.coordinator.address}_{key}"
            )
            if entity_id is not None:
                entity_ids[entity_id] = field
        if "totalHeatCycles" not in entity_ids.values():
            return None

        recorder = get_instance(self.hass)
        # After an update the recorder can spend a while migrating its
        # database; wait for it, and fail (to retry next start) if it can't.
        if not await recorder.async_db_ready:
            raise RuntimeError("The recorder's database is not available")
        # Just each state and when it was set: no attributes, no State objects.
        read = partial(
            history.get_significant_states,
            self.hass,
            include_start_time_state=False,
            significant_changes_only=False,
            minimal_response=True,
            no_attributes=True,
            compressed_state_format=True,
        )
        counter = next(
            eid for eid, field in entity_ids.items() if field == "totalHeatCycles"
        )
        counts = await recorder.async_add_executor_job(
            read, dt_util.utc_from_timestamp(0), None, [counter]
        )
        if not counts.get(counter):
            return None
        start = dt_util.utc_from_timestamp(
            counts[counter][0][COMPRESSED_STATE_LAST_UPDATED]
        ) - timedelta(seconds=1)

        # Attributes aren't read, so temperatures are taken to be in the unit
        # their sensor shows now, and a recorded profile name (select options
        # aren't recorded anyway) is matched against the Peak's names now.
        units: dict[str, str | None] = {}
        for entity_id, field in entity_ids.items():
            if field in _TEMPERATURES and (state := self.hass.states.get(entity_id)):
                units[field] = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        profile_names = [profile["name"] for profile in self.coordinator.profiles]
        replay = Replay(
            partial(_recorded_value, units=units, profile_names=profile_names),
            dt_util.get_default_time_zone(),
        )
        for window_start, window_end in history_windows(
            start, dt_util.utcnow(), _HISTORY_WINDOW
        ):
            states = await recorder.async_add_executor_job(
                read, window_start, window_end, list(entity_ids)
            )
            readings = [
                (
                    row[COMPRESSED_STATE_LAST_UPDATED],
                    entity_ids[entity_id],
                    row[COMPRESSED_STATE_STATE],
                )
                for entity_id, rows in states.items()
                for row in rows
            ]
            # Replaying is plain Python, so it runs off the event loop too.
            await self.hass.async_add_executor_job(replay.feed, readings)
        _LOGGER.debug("Rebuilt dab insights from history: %d dabs", replay.log.total)
        return replay.log


def _recorded_value(
    field: str,
    state: str,
    *,
    units: dict[str, str | None],
    profile_names: list[str],
) -> int | float | None:
    """Turn a recorded sensor state back into the poll value it came from."""
    if not isinstance(state, str):
        # The recorder can hold a state with no value.
        return None
    # Imported here so the sensor platform isn't loaded with the integration.
    from .sensor import CHAMBER, CHARGE_SOURCE, OPERATING_STATE

    slugs = {
        "operatingState": OPERATING_STATE,
        "heaterType": CHAMBER,
        "battChargeSource": CHARGE_SOURCE,
    }.get(field)
    if slugs is not None:
        for value, slug in slugs.items():
            if slug == state:
                return value
        return None
    if field == "selectedHeatCycle":
        return profile_names.index(state) if state in profile_names else None
    try:
        number = float(state)
    except ValueError:
        return None
    if field == "totalHeatCycles":
        return int(number)
    if field not in _TEMPERATURES:
        return number
    try:
        return TemperatureConverter.convert(
            number,
            units.get(field) or UnitOfTemperature.CELSIUS,
            UnitOfTemperature.CELSIUS,
        )
    except Exception:  # noqa: BLE001 - an unknown unit is no reading
        return None
