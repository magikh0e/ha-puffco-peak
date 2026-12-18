"""Diagnostics for Puffco Peak."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .coordinator import PuffcoConfigEntry, PuffcoCoordinator
from .insights import DETAILS
from .tracker import STORAGE_MINOR_VERSION, STORAGE_VERSION

# The device name carries a per-device number (shown as "Peak Pro" plus digits),
# so it identifies the Peak as much as the serial does.
_REDACT = {"serialNumber", "euid", "deviceName"}


def _redact(data: dict[str, Any]) -> dict[str, Any]:
    return {k: ("**REDACTED**" if k in _REDACT and v else v) for k, v in data.items()}


def _json_safe(value: Any) -> Any:
    """Turn raw byte values into hex strings, which JSON can hold.

    Fields of type uint8Array (such as ledBrightness) decode to bytes, and so
    can an unrecognized color, at any depth.
    """
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _insights(coordinator: PuffcoCoordinator) -> dict[str, Any] | None:
    """The dab log's health, with nothing about how much or when it's used.

    Diagnostics get posted in public issues, so no counts, times or stats:
    only where the log came from, its format, and how complete its records are.
    """
    tracker = coordinator.insights
    if tracker is None:
        return None
    dabs = tracker.log.dabs
    return {
        "storage_version": f"{STORAGE_VERSION}.{STORAGE_MINOR_VERSION}",
        "loaded_from_disk": tracker.loaded_from_disk,
        "rebuilt_from_history": tracker.rebuilt,
        "history_rebuild_done": tracker.history_done,
        "counter_seen": tracker.log.last_count is not None,
        "has_records": bool(dabs),
        # The share of records with each session detail, in percent.
        "detail_coverage": {
            name: round(
                100 * sum(getattr(dab, name) is not None for dab in dabs) / len(dabs)
            )
            for name in DETAILS
        }
        if dabs
        else {},
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PuffcoConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    return _json_safe(
        {
            "device_info": _redact(coordinator.device_info),
            "profiles": coordinator.profiles,
            "data": coordinator.data,
            "update_interval": str(coordinator.update_interval),
            "connected": coordinator.last_update_success,
            "insights": _insights(coordinator),
        }
    )
