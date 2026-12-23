"""Sensor platform for Viper SmartStart."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    DEGREE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import VehicleStatus
from .const import DOMAIN
from .coordinator import ViperCoordinator


@dataclass(frozen=True, kw_only=True)
class ViperSensorEntityDescription(SensorEntityDescription):
    """Describes a Viper sensor entity."""

    value_fn: Callable[[VehicleStatus], Any]


SENSORS: tuple[ViperSensorEntityDescription, ...] = (
    ViperSensorEntityDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        name="Battery Voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=2,
        value_fn=lambda status: status.battery_voltage,
    ),
    ViperSensorEntityDescription(
        key="signal_strength",
        translation_key="signal_strength",
        name="Cellular Signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        suggested_display_precision=0,
        value_fn=lambda status: status.signal_strength,
    ),
    ViperSensorEntityDescription(
        key="temperature",
        translation_key="temperature",
        name="Cabin Temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        value_fn=lambda status: status.temperature,
    ),
    ViperSensorEntityDescription(
        key="satellites",
        translation_key="satellites",
        name="GPS Satellites",
        icon="mdi:satellite-variant",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda status: status.satellites,
    ),
    ViperSensorEntityDescription(
        key="last_fix",
        translation_key="last_fix",
        name="Last GPS Fix",
        icon="mdi:crosshairs-gps",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda status: status.last_fix,
    ),
    ViperSensorEntityDescription(
        key="address",
        translation_key="address",
        name="Last Known Address",
        icon="mdi:map-marker",
        # States are limited to 255 characters
        value_fn=lambda status: status.address and status.address[:255],
    ),
    # Viper sends speed as text with its unit, e.g. "0.00 mph"
    ViperSensorEntityDescription(
        key="speed",
        translation_key="speed",
        name="Speed",
        icon="mdi:speedometer",
        value_fn=lambda status: status.speed,
    ),
    ViperSensorEntityDescription(
        key="heading",
        translation_key="heading",
        name="Heading",
        icon="mdi:compass",
        native_unit_of_measurement=DEGREE,
        value_fn=lambda status: status.heading,
    ),
)


def _date(value: str | None) -> str | None:
    """Return the date part of a date and time."""
    return value and value.split("T")[0]


# key, name, icon, value from the module info
MODULE_SENSORS: tuple[tuple[str, str, str, Callable[[dict[str, Any]], Any]], ...] = (
    ("module_model", "Module Model", "mdi:car-connected", lambda i: i.get("model")),
    ("module_status", "Module Status", "mdi:information", lambda i: i.get("status")),
    ("carrier", "Carrier", "mdi:antenna", lambda i: i.get("carrier")),
    ("sim_status", "SIM Status", "mdi:sim", lambda i: i.get("simStatus")),
    (
        "firmware",
        "Firmware",
        "mdi:chip",
        # Without the build ID that follows: "1.0.43 (5b31...)"
        lambda i: (i.get("firmware") or "").split(" (")[0] or None,
    ),
    (
        "install_date",
        "Install Date",
        "mdi:calendar-check",
        lambda i: _date(i.get("installDate")),
    ),
    (
        "ship_date",
        "Ship Date",
        "mdi:calendar-export",
        lambda i: _date(i.get("shipDate")),
    ),
    (
        "auto_renew",
        "Plan Auto-Renew",
        "mdi:autorenew",
        lambda i: {True: "On", False: "Off"}.get(i.get("isAutoRenew")),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Viper SmartStart sensors."""
    coordinator: ViperCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[SensorEntity] = []
    for vehicle_id in coordinator.get_vehicle_ids():
        for description in SENSORS:
            entities.append(ViperSensor(coordinator, vehicle_id, description))
        entities.append(ViperLastUpdatedSensor(coordinator, vehicle_id))
        if vehicle := coordinator.get_vehicle(vehicle_id):
            for key, name, icon, value_fn in MODULE_SENSORS:
                value = value_fn(vehicle.module_info)
                entities.append(
                    ViperModuleSensor(coordinator, vehicle_id, key, name, icon, value)
                )
    # The quota is per account, so one sensor, shown on the first vehicle.
    for vehicle_id in coordinator.get_vehicle_ids()[:1]:
        entities.append(ViperApiCallsSensor(coordinator, vehicle_id))

    async_add_entities(entities)


class ViperSensor(CoordinatorEntity[ViperCoordinator], SensorEntity):
    """Representation of a Viper sensor."""

    entity_description: ViperSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ViperCoordinator,
        vehicle_id: str,
        description: ViperSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._vehicle_id = vehicle_id
        self._attr_unique_id = f"{vehicle_id}_{description.key}"
        self._attr_device_info = coordinator.get_device_info(vehicle_id)

    @property
    def native_value(self) -> Any:
        """Return the state of the sensor."""
        if self.coordinator.data is None:
            return None
        status = self.coordinator.data.get(self._vehicle_id)
        if status is None:
            return None
        return self.entity_description.value_fn(status)


class ViperModuleSensor(SensorEntity):
    """A fact about the module, read once at startup."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: ViperCoordinator,
        vehicle_id: str,
        key: str,
        name: str,
        icon: str,
        value: str | None,
    ) -> None:
        """Initialize the sensor."""
        self._attr_name = name
        self._attr_icon = icon
        self._attr_native_value = value
        self._attr_unique_id = f"{vehicle_id}_{key}"
        self._attr_device_info = coordinator.get_device_info(vehicle_id)


class ViperLastUpdatedSensor(CoordinatorEntity[ViperCoordinator], SensorEntity):
    """Sensor showing when vehicle status was last updated."""

    _attr_has_entity_name = True
    _attr_name = "Last Updated"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-outline"

    def __init__(
        self,
        coordinator: ViperCoordinator,
        vehicle_id: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._vehicle_id = vehicle_id
        self._attr_unique_id = f"{vehicle_id}_last_updated"
        self._attr_device_info = coordinator.get_device_info(vehicle_id)

    @property
    def native_value(self) -> datetime | None:
        """Return the last update timestamp."""
        return self.coordinator.last_updated


class ViperApiCallsSensor(SensorEntity):
    """API calls made this calendar year.

    Not a CoordinatorEntity: it must stay available when updates fail.
    """

    _attr_has_entity_name = True
    _attr_name = "API Calls This Year"
    _attr_icon = "mdi:counter"
    _attr_native_unit_of_measurement = "calls"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_should_poll = False

    def __init__(self, coordinator: ViperCoordinator, vehicle_id: str) -> None:
        """Initialize the sensor."""
        self._counter = coordinator.call_counter
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_api_calls"
        self._attr_device_info = coordinator.get_device_info(vehicle_id)

    async def async_added_to_hass(self) -> None:
        """Update whenever a call is made."""
        self._counter.on_change = self.async_write_ha_state

    async def async_will_remove_from_hass(self) -> None:
        """Stop listening."""
        self._counter.on_change = None

    @property
    def native_value(self) -> int:
        """Return the number of calls this year."""
        return self._counter.count
