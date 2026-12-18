"""The Puffco Peak integration."""

from __future__ import annotations

import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import CONF_ADDRESS
from .coordinator import PuffcoConfigEntry, PuffcoCoordinator
from .tracker import InsightsTracker

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.BUTTON,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
]


async def async_setup_entry(hass: HomeAssistant, entry: PuffcoConfigEntry) -> bool:
    """Set up Puffco Peak from a config entry."""
    address: str = entry.data[CONF_ADDRESS]
    coordinator = PuffcoCoordinator(hass, entry, address)
    await coordinator.async_config_entry_first_refresh()

    coordinator.insights = InsightsTracker(hass, coordinator)
    await coordinator.insights.async_load()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # After the platforms, so the sensors whose history fills a new log are in
    # the entity registry.
    entry.async_create_background_task(
        hass, coordinator.insights.async_start(), "puffco_peak insights"
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PuffcoConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        if entry.runtime_data.insights is not None:
            await entry.runtime_data.insights.async_stop()
        await entry.runtime_data.async_shutdown()
    return unloaded
