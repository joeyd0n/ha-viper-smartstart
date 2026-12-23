"""Switch platform for Viper SmartStart."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api import VehicleStatus, ViperApiError, ViperAuthError
from .const import DOMAIN
from .coordinator import ViperCoordinator

_LOGGER = logging.getLogger(__name__)

# How long to show the last commanded state when the vehicle does not report
# its own. Kept short because the engine shuts itself off after its run time.
ASSUMED_STATE_DURATION = timedelta(minutes=15)

# One command at a time: two overlapping toggles would cancel each other out.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Viper SmartStart switches."""
    coordinator: ViperCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[ViperRemoteStartSwitch] = []
    for vehicle_id in coordinator.get_vehicle_ids():
        entities.append(ViperRemoteStartSwitch(coordinator, vehicle_id))

    async_add_entities(entities)


class ViperRemoteStartSwitch(CoordinatorEntity[ViperCoordinator], SwitchEntity):
    """Representation of the remote start switch."""

    _attr_has_entity_name = True
    _attr_name = "Remote Start"
    _attr_icon = "mdi:car-key"
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: ViperCoordinator,
        vehicle_id: str,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._vehicle_id = vehicle_id
        self._attr_unique_id = f"{vehicle_id}_remote_start"
        self._attr_device_info = coordinator.get_device_info(vehicle_id)
        self._assumed_is_on: bool | None = None
        self._assumed_until: datetime | None = None
        self._cancel_expiry: CALLBACK_TYPE | None = None

    @property
    def _status(self) -> VehicleStatus | None:
        """Return the latest status for this vehicle."""
        return (self.coordinator.data or {}).get(self._vehicle_id)

    @property
    def _assumed_state(self) -> bool | None:
        """Return the last commanded state while it is still plausible."""
        if self._assumed_until is None or dt_util.utcnow() >= self._assumed_until:
            return None
        return self._assumed_is_on

    @property
    def is_on(self) -> bool | None:
        """Return true if remote starter is active.

        What the vehicle reports wins; the last command only fills the gap.
        """
        status = self._status
        if status is not None and status.remote_starter_active is not None:
            return status.remote_starter_active
        return self._assumed_state

    def _assume(self, is_on: bool) -> None:
        """Remember the commanded state for a limited time."""
        self._clear_expiry()
        self._assumed_is_on = is_on
        self._assumed_until = dt_util.utcnow() + ASSUMED_STATE_DURATION
        self._cancel_expiry = async_call_later(
            self.hass, ASSUMED_STATE_DURATION, self._handle_expiry
        )

    @callback
    def _handle_expiry(self, _now: datetime) -> None:
        """Stop showing the assumed state."""
        self._cancel_expiry = None
        self._assumed_until = None
        self.async_write_ha_state()

    def _clear_expiry(self) -> None:
        """Cancel a pending expiry callback."""
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None

    async def async_will_remove_from_hass(self) -> None:
        """Clean up the pending expiry callback."""
        self._clear_expiry()
        await super().async_will_remove_from_hass()

    @property
    def available(self) -> bool:
        """Return if the switch is available."""
        if not super().available:
            return False
        # Check if we have status data
        if self.coordinator.data is None:
            return False
        status = self.coordinator.data.get(self._vehicle_id)
        if status is None:
            return False
        return True

    async def _async_toggle_engine(self, action: str, target: bool) -> None:
        """Send the toggle command and record the outcome."""
        _LOGGER.debug("Sending remote %s command to %s", action, self._vehicle_id)
        try:
            reply = await self.coordinator.api.remote_start(self._vehicle_id)
        except (ViperAuthError, ViperApiError) as err:
            raise HomeAssistantError(
                f"Failed to remote {action} {self._vehicle_id}: {err}"
            ) from err

        if reply is None:
            raise HomeAssistantError(
                f"Remote {action} command failed for {self._vehicle_id}"
            )

        # Drop the engine state from before the command, then take whatever the
        # reply reports. Without a report, show the commanded state.
        if (status := self._status) is not None:
            status.remote_starter_active = None
        reported = reply.remote_starter_active
        self._assume(target if reported is None else reported)
        self.coordinator.apply_command_status(self._vehicle_id, reply)
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on remote start."""
        # The command is a toggle: sending it while running would stop the engine
        if self.is_on:
            _LOGGER.debug("Remote starter already active for %s", self._vehicle_id)
            return
        if (status := self._status) is not None and status.ignition_on:
            _LOGGER.warning(
                "Cannot remote start %s - ignition is already on",
                self._vehicle_id,
            )
            return

        await self._async_toggle_engine("start", True)
        # Enable boosted polling to monitor remote start status
        self.coordinator.start_boosted_polling()
        # Refresh data after command with delay
        self.coordinator.schedule_refresh_after_action()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off remote start (stop the engine)."""
        status = self._status
        if status is not None and status.remote_starter_active is False:
            # The cached value may predate a start from the key fob or the app,
            # or from seconds ago, so ask the vehicle before ignoring the request.
            await self.coordinator.async_refresh()
            status = self._status

        active = status.remote_starter_active if status is not None else None
        if active is False:
            # Sending the toggle now would START the engine.
            _LOGGER.debug("Remote starter not active for %s", self._vehicle_id)
            if self._assumed_state:
                raise HomeAssistantError(
                    f"Viper reports {self._vehicle_id} is not remote started, so "
                    "no stop command was sent (it would start the engine)"
                )
            return

        if active is None and self._assumed_state is False:
            # We just stopped it; a repeated request must not start it again.
            _LOGGER.debug("Stop already sent for %s", self._vehicle_id)
            return

        # Some vehicles report the ignition as on during a remote start, so only
        # treat it as "driving on the key" if we have no sign of a remote start.
        if (
            active is None
            and not self._assumed_state
            and status is not None
            and status.ignition_on
        ):
            raise HomeAssistantError(
                f"Cannot stop {self._vehicle_id}: the ignition is on and no "
                "remote start is known to be active"
            )

        # Unknown state is not a reason to ignore the request: many modules
        # never report it, and the user can see whether the engine is running.
        await self._async_toggle_engine("stop", False)
        # Refresh data after command with delay
        self.coordinator.schedule_refresh_after_action()

        if self.is_on:
            raise HomeAssistantError(
                f"Viper reports {self._vehicle_id} is running after the stop "
                "command. The engine may have been off already, in which case it "
                "has just been started - check the vehicle"
            )
