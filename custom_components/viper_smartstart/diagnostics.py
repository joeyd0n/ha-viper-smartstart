"""Diagnostics for Viper SmartStart."""

from __future__ import annotations

import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import ViperCoordinator

# Viper's fields are undocumented, so show only values known to be harmless and
# reduce the rest to their type, rather than listing what to hide.
SHOW = (
    "battery", "carrier", "code", "firmware", "fuel", "make", "message", "model",
    "network", "odometer", "rssi", "satellites", "signal", "temperature",
    "valuename", "valuetype", "valueunit", "version", "voltage", "year",
)
HIDE = ("appmessage", "id", "imei", "number", "phone", "serial")


def _redact(value: Any, key: str = "") -> Any:
    """Return the structure of ``value`` with only harmless values shown."""
    if isinstance(value, dict):
        return {
            "<number>" if str(k).isdigit() else k: _redact(v, str(k).lower())
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(item, key) for item in value]
    if value is None or value == "" or isinstance(value, bool):
        return value
    if any(word in key for word in SHOW) and not any(word in key for word in HIDE):
        return value
    if key == "textvalue":
        # The shape is enough to tell what it is
        return re.sub(r"\d", "9", re.sub(r"[^\W\d_]", "a", str(value)))
    return f"<{type(value).__name__}>"


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return what Viper currently sends for each vehicle."""
    coordinator: ViperCoordinator = hass.data[DOMAIN][entry.entry_id]
    return {
        "api_calls_this_year": coordinator.call_counter.count,
        "vehicles": [
            _redact(await coordinator.api.get_raw_replies(vehicle_id))
            for vehicle_id in coordinator.get_vehicle_ids()
        ],
    }
